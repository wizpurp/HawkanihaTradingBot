"""Webull chosen in the dashboard: entries, exits and switching through the real dashboard code."""
import copy
import os
import time
import unittest
from unittest.mock import Mock, patch

import dashboard
from broker_connection import BrokerGateway, Connection
from tests import test_option_bid_exits as exits
from tests.fake_webull import ACCOUNT, LIVE, FakeWebull, SdkError
from webull_broker import WebullAdapter

CALL, PUT = "SPY301220C00700000", "SPY301220P00700000"
REAL_QUOTE = dashboard.get_market_quote


def make_gateway(api, state_file):
    gateway = BrokerGateway(Mock(), api.clock)
    gateway._webull = WebullAdapter(api.open, api.clock, api.sleep, state_file=state_file)
    return gateway


class WebullDashboardCase(exits.BidExitCase):
    def setUp(self):
        super().setUp()
        self.config.update(
            broker="webull", broker_environment="sandbox", bot_enabled=True, auto_entries_enabled=True,
            bot_budget=100, maximum_position_cost_dollars=100, max_open_contracts=1,
            require_realtime_entry_quotes=False)
        self.original_config = copy.deepcopy(self.config)
        self.connection = ACCOUNT
        self.api = FakeWebull(time.time())
        self.api.books = {CALL: ("0.28", "0.30"), PUT: ("0.24", "0.26")}
        self.buy_state = os.path.join(self.directory.name, "webull_buys.json")
        self.gateway = make_gateway(self.api, self.buy_state)
        for name, value in (("BROKER", self.gateway), ("submit_option_order", exits.REAL_SUBMIT_ORDER),
                            ("broker_request", exits.REAL_BROKER_REQUEST), ("get_market_quote", REAL_QUOTE),
                            ("WEBULL_EXIT_CANCEL_SECONDS", 0)):
            item = patch.object(dashboard, name, value)
            item.start()
            self.addCleanup(item.stop)

    def placed(self):
        return [call[1][0] for call in self.api.calls if call[0] == "place"]

    def buy(self, contracts=1, ask="0.30", outcome=None):
        contract = {"symbol": CALL, "bid": "0.28", "ask": ask, "last": "0.29"}
        with patch.object(dashboard, "log_direction_safety_result", return_value={"passed": True}), \
                patch.object(dashboard, "log_trade", return_value={}) as log, patch.object(dashboard, "log_bot_audit"):
            result = dashboard.execute_entry_buy(self.config, "BUY CALL", "CALL", contract, contracts, 0.29, {}, outcome=outcome)
        return result, log


class WebullEntryTests(WebullDashboardCase):
    def test_entry_is_capped_at_the_checked_ask(self):
        self.api.books[CALL] = ("0.45", "0.50")  # Price jumped after selection.
        outcome = {}
        result, log = self.buy(outcome=outcome)
        self.assertTrue(result)
        self.assertEqual(outcome["execution_status"], "FILLED")
        self.assertEqual(self.placed()[0]["limit_price"], "0.30")
        diagnostics = log.call_args.kwargs["execution_diagnostics"]
        self.assertEqual((diagnostics["EntryRequestedOrderType"], diagnostics["EntryRequestedOrderPrice"],
                          diagnostics["EntryBrokerFillPrice"]), ("limit", 0.30, 0.30))

    def test_missing_ask_never_falls_back_to_an_unchecked_price(self):
        self.api.books[CALL] = ("1.90", "2.00")
        self.buy(ask=None)
        self.assertEqual([order["limit_price"] for order in self.placed()], ["0.29"])

    def test_budget_and_buying_power_still_decide(self):
        self.assertFalse(self.buy(ask="1.01")[0])  # $101 against the $100 bot budget.
        self.api.balance["account_currency_assets"][0]["option_buying_power"] = "29.99"
        self.assertFalse(self.buy()[0])
        self.assertEqual(self.placed(), [])

    def test_unfilled_entry_logs_no_trade(self):
        self.api.fill_on_place = False
        outcome = {}
        result, log = self.buy(outcome=outcome)
        self.assertFalse(result)
        log.assert_not_called()
        self.assertEqual(outcome["execution_status"], "CANCELLED")

    def test_partial_entry_logs_only_the_bought_quantity(self):
        self.config["max_open_contracts"] = self.original_config["max_open_contracts"] = 5
        self.api.fill_quantity = 2
        result, log = self.buy(contracts=3)
        self.assertTrue(result)
        self.assertEqual(log.call_args.args[:3], ("BUY", CALL, 2))

    def test_position_cap_and_unreadable_positions_block_entry(self):
        self.api.hold(CALL, 1, "0.30")
        self.assertFalse(self.buy()[0])
        self.api.positions = []
        self.api.fail["positions"] = SdkError(500)
        self.assertFalse(self.buy()[0])
        self.assertEqual(self.placed(), [])

    def test_strict_freshness_uses_webull_timestamps(self):
        self.config.update(require_realtime_entry_quotes=True, max_entry_quote_age_seconds=5)
        self.original_config = copy.deepcopy(self.config)
        self.api.quote_age = 6
        outcome = {}
        self.assertFalse(self.buy(outcome=outcome)[0])
        self.assertIn("exceeds 5s", outcome["execution_reason"])
        self.assertEqual(self.placed(), [])

    def test_guard_is_repeated_after_the_preview(self):
        checks = []

        def guard(config):
            checks.append("preview" in self.api.names())
            if checks[-1]:
                raise dashboard.EntryBlocked("quote went stale")
        ok, reason, status, _ = dashboard.submit_and_parse_option_order(CALL, 1, "buy_to_open", "TEST", entry_guard=guard)
        self.assertEqual((ok, reason, status, checks), (False, "quote went stale", 0, [False, True]))
        self.assertEqual(self.placed(), [])

    def test_contract_selection_works_from_webull_data(self):
        with patch.object(dashboard, "scanner_market_is_open", return_value=True):
            self.assertEqual(dashboard.select_atm_contract("SPY", "PUT")["symbol"], PUT)
            chosen = dashboard.select_closest_contract_within_budget("SPY", "CALL", 30, 1)
        self.assertEqual((chosen["symbol"], chosen["expiration"]), (CALL, "2030-12-20"))


class WebullExitTests(WebullDashboardCase):
    def setUp(self):
        super().setUp()
        self.api.hold(CALL, 1, "0.40")
        self.positions = dashboard.get_position()

    def poll(self):
        self.gateway.webull.cache.clear()  # Quotes are timed against the real clock here.
        return dashboard.fast_exit_poll(self.config, self.positions)

    def pending(self):
        return list(dashboard.BOT_STATE["pending_exit_orders"].values())

    def test_position_entry_price(self):
        self.assertEqual((self.positions[0]["symbol"], self.positions[0]["cost_basis"]), (CALL, 40))

    def test_no_exit_above_the_stop(self):
        self.api.books[CALL] = ("0.39", "0.41")
        self.poll()
        self.assertEqual(self.placed(), [])

    def test_stop_loss_sells_and_logs_the_fill_once(self):
        self.poll()  # Bid 0.28 is under the 20% stop at 0.32.
        self.poll()
        self.assertEqual([order["side"] for order in self.placed()], ["SELL"])
        row, = self.sell_rows()
        self.assertEqual((row["Symbol"], float(row["ExitBrokerFillPrice"]), row["ExitRequestedOrderType"]), (CALL, 0.26, "limit"))
        self.assertEqual(self.pending(), [])

    def test_unfilled_exit_is_cancelled_then_sent_again(self):
        self.api.fill_on_place = False
        self.poll()
        self.assertEqual(self.api.names().count("cancel"), 1)
        self.poll()  # Cancellation confirmed; the stop is armed again.
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.sell_rows(), [])
        self.assertEqual(len(self.placed()), 1)
        self.api.fill_on_place = True
        self.api.books[CALL] = ("0.20", "0.22")
        dashboard.BOT_STATE["exit_retry_after"].clear()
        self.poll()
        self.assertEqual([order["limit_price"] for order in self.placed()], ["0.26", "0.19"])
        self.assertEqual(len(self.sell_rows()), 1)

    def test_working_exit_is_never_duplicated(self):
        self.api.fill_on_place, self.api.ignore_cancel = False, True
        for _ in range(4):
            self.poll()
        self.assertEqual(len(self.placed()), 1)
        self.assertEqual(len(self.pending()), 1)

    def test_exit_without_a_reply_is_reconciled_not_resent(self):
        self.api.fail["place"] = SdkError()
        self.poll()
        self.assertEqual(self.pending()[0]["phase"], "SEND_UNCONFIRMED")
        dashboard.process_all_pending_exits(self.positions)
        self.assertEqual(self.pending(), [])
        self.assertEqual((len(self.placed()), len(self.sell_rows())), (1, 1))

    def test_refused_exit_keeps_the_position_protected(self):
        self.api.fail["place"] = SdkError(417, "SOME_REASON")
        self.poll()
        self.assertEqual((self.pending(), self.sell_rows()), ([], []))
        self.assertTrue(dashboard.BOT_STATE["exit_retry_after"])

    def test_exit_state_is_separate_from_tradier(self):
        webull = dashboard.exit_broker_scope(self.config)
        self.connection = Connection("sandbox", ACCOUNT.account, "t")
        tradier = dashboard.exit_broker_scope(self.config)
        self.assertRegex(tradier, r"^sandbox:[0-9a-f]{16}$")
        self.assertEqual(webull, "webull-" + tradier)


class BrokerSelectionTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeWebull(time.time())
        self.gateway = make_gateway(self.api, os.devnull)  # These tests place no orders.
        self.tradier = Connection("sandbox", "VA123456", "token")
        self.gateway.transport.get.side_effect = lambda url, **_: Mock(status_code=200, json=lambda: (
            {"positions": self.tradier_positions} if url.endswith("positions") else
            {"balances": {"account_number": "VA123456", "account_type": "cash", "pending_orders_count": 0}}))
        self.tradier_positions = "null"
        self.config = {"broker": "tradier", "broker_environment": "sandbox", "bot_enabled": True,
                       "strategy": {}, "entry_rules": {}, "scanner": {}}

    def resolve(self, config, environ=None):
        if config.get("broker") == "webull":
            return LIVE if config["broker_environment"] == "live" else ACCOUNT
        return self.tradier

    def save(self, **form):
        form = {"bot_enabled": "on", "auto_entries_enabled": "on", "mode": "sandbox", **form}
        with patch.object(dashboard, "BROKER", self.gateway), patch.object(dashboard, "resolve_connection", self.resolve), \
                patch.object(dashboard, "load_config", side_effect=lambda: copy.deepcopy(self.config)), \
                patch.object(dashboard, "clear_pending_entry") as clear, patch.object(dashboard, "save_config") as save, \
                patch.dict(dashboard.BOT_STATE):
            response = dashboard.app.test_client().post("/save-settings", data=form)
        self.cleared = clear.called
        return response, save.call_args.args[0] if save.called else None

    def test_switching_broker_turns_the_bot_off(self):
        for start, target in (("tradier", "webull"), ("webull", "tradier")):
            self.config["broker"] = start
            response, saved = self.save(broker=target)
            self.assertEqual(response.status_code, 302)
            self.assertEqual((saved["broker"], saved["bot_enabled"], saved["auto_entries_enabled"], saved["broker_selection_version"]),
                             (target, False, False, 1))
            self.assertTrue(self.cleared)

    def test_open_position_on_either_broker_blocks_the_switch(self):
        self.tradier_positions = {"position": {"quantity": 1}}
        self.assertEqual(self.save(broker="webull")[0].status_code, 400)
        self.config["broker"] = "webull"
        self.api.hold("SPY301220C00700000", 1, "0.30")
        self.assertEqual(self.save(broker="tradier")[0].status_code, 400)

    def test_unreachable_webull_account_cannot_be_selected(self):
        self.api.accounts = []
        response, saved = self.save(broker="webull")
        self.assertEqual((response.status_code, saved), (400, None))
        self.assertIn("could not be validated", response.text)

    def test_missing_field_keeps_the_broker_and_unknown_is_refused(self):
        self.config["broker"] = "webull"
        response, saved = self.save()
        self.assertEqual((response.status_code, saved["broker"], saved["bot_enabled"]), (302, "webull", True))
        self.assertEqual(self.save(broker="robinhood")[0].status_code, 400)

    def test_bot_cannot_be_enabled_on_live_webull(self):
        self.config.update(broker="webull", broker_environment="live")
        response, saved = self.save(mode="live")
        self.assertEqual((response.status_code, saved), (400, None))
        response, saved = self.save(mode="live", bot_enabled="")
        self.assertFalse(saved["bot_enabled"])

    def test_tradier_orders_are_unchanged(self):
        with patch.object(dashboard, "load_config", return_value={"symbol": "SPY"}), \
                patch.object(dashboard, "broker_request", return_value=Mock(status_code=200, text="{}")) as request:
            dashboard.submit_option_order(CALL, 1, limit_price=0.3)
        self.assertEqual(request.call_args.kwargs["data"], {
            "class": "option", "symbol": "SPY", "option_symbol": CALL, "side": "buy_to_open",
            "quantity": "1", "type": "market", "duration": "day"})

    def test_settings_page_offers_both_brokers(self):
        with patch.object(dashboard, "BROKER", self.gateway), patch.object(dashboard, "resolve_connection", self.resolve), \
                patch.object(dashboard, "scanner_market_is_open", return_value=False):
            page = dashboard.app.test_client().get("/").text
        self.assertRegex(page, r'<select name="broker">\s*<option value="tradier" selected>Tradier</option>\s*<option value="webull"')

    def test_account_panel_names_broker_and_permission(self):
        for config, broker, permission in ((self.config, "Tradier", False), (dict(self.config, broker="webull"), "Webull", True)):
            with patch.object(dashboard, "BROKER", self.gateway), patch.object(dashboard, "resolve_connection", self.resolve), \
                    patch.object(dashboard, "load_config", return_value=config):
                html = dashboard.app.test_client().get("/api/account").json["html"]
            self.assertIn(broker, html)
            self.assertEqual("Options Permission" in html, permission)
            self.assertNotIn(ACCOUNT.account, html)


if __name__ == "__main__":
    unittest.main()
