import os
from pathlib import Path
import shutil
import subprocess
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import dashboard
from broker_connection import BrokerGateway, Connection


class AccountQuoteStatusTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(dashboard.MARKET_TZ)
        self.quote = {"symbol": "SPY261124C00550000", "bid": 1.1, "ask": 1.2, "last": 1.0,
                      "bid_date": self.now.isoformat(), "ask_date": self.now.isoformat(),
                      "trade_date": (self.now - timedelta(hours=2)).isoformat()}

    def status(self, quote=None, **extra):
        with patch.object(dashboard, "market_now", return_value=self.now), patch.object(dashboard.time, "time", return_value=self.now.timestamp()):
            return dashboard.account_quote_status(dict(quote=self.quote if quote is None else quote,
                                                       success=self.now.timestamp(), **extra))

    def test_old_last_with_fresh_two_sided_quote_is_displayed_fresh(self):
        status = self.status()
        self.assertEqual(status["status"], "FRESH")
        self.assertEqual(status["price_source"], "BID_ASK")
        self.assertEqual(status["last_trade_status"], "STALE / UNVERIFIED")
        self.assertEqual(status["last_trade_age_seconds"], 7200)
        self.assertEqual(status["symbol"], self.quote["symbol"])

    def test_invalid_quotes_cannot_be_fresh(self):
        for changes in ({"bid": 0}, {"ask": -1}, {"bid": 2}, {"ask": "bad"}, {"bid": float("nan")}, {"ask": float("inf")}):
            with self.subTest(changes=changes):
                quote = dict(self.quote, trade_date=self.now.isoformat(), **changes)
                self.assertEqual(self.status(quote)["status"], "INVALID QUOTE")

    def test_missing_and_stale_bid_ask_times_are_unverified(self):
        for stamp in (None, (self.now - timedelta(minutes=5)).isoformat(), (self.now + timedelta(minutes=1)).isoformat()):
            with self.subTest(stamp=stamp):
                self.assertEqual(self.status(dict(self.quote, ask_date=stamp))["status"], "STALE / UNVERIFIED")

    def test_quote_error_remains_quote_error(self):
        self.assertEqual(self.status(error="Quote request failed")["status"], "CONNECTION ERROR")
        self.assertEqual(self.status({})["status"], "STALE / UNVERIFIED")

    def test_gateway_latest_quote_scope_is_explicit_and_account_independent(self):
        connection = Connection("live", "ACCOUNT", "TOKEN")
        gateway = BrokerGateway(Mock(), lambda: self.now.timestamp())
        gateway.observe_quote(connection, {"symbol": "SPY", "last": 550})
        gateway.observe_quote(connection, self.quote)
        account = {"environment_label": "LIVE — REAL MONEY", "validated": True, "connection_status": "CONNECTED", "balances": {}}
        with patch.object(dashboard, "BROKER", gateway), patch.object(dashboard, "load_config", return_value={}), \
             patch.object(dashboard, "resolve_connection", return_value=connection), patch.object(gateway, "account", return_value=dict(account)):
            result = dashboard.connected_account_snapshot()
            self.assertEqual(result["market_data"]["symbol"], self.quote["symbol"])
            self.assertIn("Most recently fetched", result["market_data"]["observation_scope"])
            gateway.quote_failed(connection, "Bad quote")
            result = dashboard.connected_account_snapshot()
            self.assertTrue(result["validated"])
            self.assertEqual(result["environment_label"], "LIVE — REAL MONEY")
            self.assertEqual(result["market_data"]["status"], "CONNECTION ERROR")
        gateway.transport.post.assert_not_called()

    def test_quote_diagnostic_exception_does_not_change_account_validation(self):
        connection = Connection("live", "ACCOUNT", "TOKEN")
        gateway = BrokerGateway(Mock())
        with patch.object(dashboard, "BROKER", gateway), patch.object(dashboard, "load_config", return_value={}), \
             patch.object(dashboard, "resolve_connection", return_value=connection), \
             patch.object(gateway, "account", return_value={"environment_label": "LIVE — REAL MONEY", "validated": True, "balances": {}}), \
             patch.object(dashboard, "account_quote_status", side_effect=ValueError("bad data")):
            result = dashboard.connected_account_snapshot()
        self.assertTrue(result["validated"])
        self.assertEqual(result["market_data"]["status"], "INVALID QUOTE")

    def test_entry_freshness_protection_still_rejects_old_last(self):
        with patch.object(dashboard, "market_data_environment", return_value="PRODUCTION"):
            allowed, _ = dashboard.entry_quote_freshness(
                {"require_realtime_entry_quotes": True, "max_entry_quote_age_seconds": 30}, self.quote,
                {"price": 550, "spy_quote_timestamp": self.now.isoformat()})
        self.assertFalse(allowed)
        self.assertEqual(dashboard.quote_execution_snapshot(self.quote)["price_source"], "LAST")

    def test_browser_render_and_refresh_failures_do_not_falsify_broker_status(self):
        node = shutil.which("node") or (r"C:\Program Files\nodejs\node.exe" if os.path.exists(r"C:\Program Files\nodejs\node.exe") else None)
        if node is None:
            self.skipTest("Node needed for JavaScript DOM regression")
        source = Path(dashboard.__file__).read_text(encoding="utf-8")
        code = source.split("let accountRefreshBusy = false;", 1)[1].split("\nupdateConnectedAccount();", 1)[0]
        code = "let accountRefreshBusy = false;" + code.replace("{{", "{").replace("}}", "}")
        harness = r'''
const assert = require('assert');
const label = {textContent: ''};
const refresh = {textContent: ''};
const panel = {get innerHTML() { return ''; }, set innerHTML(v) { throw new Error('render failed'); }};
global.document = {getElementById(id) { return {'broker-environment-label':label,'account-refresh-status':refresh,'connected-account':panel}[id]; }};
let failingFetch = false;
async function getJson() { if(failingFetch) throw new Error('network'); return {account:{environment_label:'LIVE — REAL MONEY'},html:'<p>ok</p>'}; }
'''
        harness += code + r'''
(async () => {
await updateConnectedAccount();
assert.equal(label.textContent, 'LIVE — REAL MONEY');
assert.match(refresh.textContent, /rendering failed/);
failingFetch = true;
await updateConnectedAccount();
assert.match(label.textContent, /LIVE — REAL MONEY.*last response/);
assert.doesNotMatch(label.textContent, /CONNECTION ERROR/);
document.getElementById = () => null;
failingFetch = false;
await updateConnectedAccount();
assert.equal(accountRefreshBusy, false);
})().catch(e => {console.error(e);process.exitCode=1;});
'''
        result = subprocess.run([node, "-e", harness], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
