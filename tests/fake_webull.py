"""An in-memory Webull that answers like the documented API. No network.

Field names follow developer.webull.com and SDK 3.1.4; nothing here proves how
the real service behaves.
"""
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from webull_broker import OCC, WebullAccount

NEW_YORK = ZoneInfo("America/New_York")
NOW = datetime(2027, 1, 4, 11, 0, tzinfo=NEW_YORK).timestamp()
EXPIRY = "2027-01-04"
CALL, PUT = "SPY270104C00700000", "SPY270104P00700000"
ACCOUNT = WebullAccount("sandbox", "ACCT99998888", "private-app-secret", "private-app-key")
LIVE = WebullAccount("live", "ACCT99998888", "private-app-secret", "private-app-key")


class SdkError(Exception):
    """Shaped like webull.core.exception.exceptions.ServerException."""

    def __init__(self, http_status=None, error_code=None):
        super().__init__("SDK text that may quote ACCT99998888")
        self.http_status, self.error_code = http_status, error_code


class FakeWebull:
    def __init__(self, now=NOW):
        self.now = now
        self.calls = []
        self.fail = {}        # name -> exception, or a list of exceptions/None used in turn
        self.orders = {}
        self.fill_on_place = True
        self.fill_quantity = None
        self.ignore_cancel = False
        self.hidden = set()   # client order ids missing from the list endpoints
        self.accounts = [
            {"account_id": "OTHER", "account_number": "ACCT11112222", "account_type": "MARGIN", "account_class": "INDIVIDUAL_MARGIN"},
            {"account_id": "INTERNAL1", "account_number": "ACCT99998888", "account_type": "CASH", "account_class": "INDIVIDUAL_CASH"}]
        self.balance = {
            "total_net_liquidation_value": "500.00", "total_cash_balance": "400.00", "total_market_value": "100.00",
            "total_unrealized_profit_loss": "-10.00",
            "account_currency_assets": [{"currency": "USD", "settled_cash": "350.00", "unsettled_cash": "50.00",
                                         "buying_power": "350.00", "option_buying_power": "300.00"}]}
        self.positions = []
        self.books = {CALL: ("0.28", "0.30"), PUT: ("0.24", "0.26")}
        self.spot = "700.10"
        self.quote_age = 1
        self.contract_changes = {}
        self.preview = {"estimated_cost": "30.10", "estimated_transaction_fee": "0.10"}
        self.minute = []
        self.daily = []

    # test controls

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def open(self, credentials, **options):
        self.calls.append(("connect", options))
        self._fail("connect")
        trade = SimpleNamespace(account_v2=self, order_v3=self)
        return trade, SimpleNamespace(instrument=self, market_data=self, option_market_data=self)

    def names(self):
        return [call[0] for call in self.calls]

    def millis(self, age=0):
        return str(int((self.now - age) * 1000))

    def _fail(self, name):
        failure = self.fail.get(name)
        if isinstance(failure, list):
            failure = failure.pop(0) if failure else None
        if failure:
            raise failure

    def reply(self, name, payload, *args):
        self.calls.append((name, *args))
        self._fail(name)
        body = json.dumps(payload)
        return SimpleNamespace(status_code=200, json=lambda: json.loads(body))

    # accounts

    def get_account_list(self):
        return self.reply("accounts", self.accounts)

    def get_account_balance(self, account_id):
        assert account_id == "INTERNAL1"
        return self.reply("balance", self.balance)

    def get_account_position(self, account_id):
        assert account_id == "INTERNAL1"
        return self.reply("positions", self.positions)

    def hold(self, symbol, quantity, cost):
        root, expiry, kind, strike = OCC.fullmatch(symbol).groups()
        self.positions = [{
            "position_id": "P1", "currency": "USD", "quantity": str(quantity), "symbol": root, "option_strategy": "SINGLE",
            "instrument_type": "OPTION", "cost_price": str(cost), "legs": [{
                "symbol": root, "quantity": str(quantity), "option_type": "CALL" if kind == "C" else "PUT",
                "option_expire_date": f"20{expiry[:2]}-{expiry[2:4]}-{expiry[4:]}",
                "option_exercise_price": str(int(strike) / 1000), "option_contract_multiplier": "100"}]}]

    # market data

    def contract(self, symbol):
        root, expiry, kind, strike = OCC.fullmatch(symbol).groups()
        return {"symbol": symbol, "status": "LISTING", "tradable_status": "OC", "root_symbol": root,
                "expiration_date": f"20{expiry[:2]}-{expiry[2:4]}-{expiry[4:]}", "underlying_symbol": root,
                "option_type": "CALL" if kind == "C" else "PUT", "strike_price": str(int(strike) / 1000),
                "multiplier": "100", "currency": "USD", "def_type": "STANDARD", **self.contract_changes.get(symbol, {})}

    def list_option_contracts(self, pagination_key=None, option_symbols=None, underlying_symbols=None, option_type=None,
                              start_date=None, strike_price_gte=0, strike_price_lte=1e9, status=None):
        rows = [self.contract(symbol) for symbol in sorted(self.books)]
        rows = [row for row in rows
                if option_symbols in (None, row["symbol"]) and option_type in (None, row["option_type"])
                and start_date in (None, row["expiration_date"])
                and float(strike_price_gte) <= float(row["strike_price"]) <= float(strike_price_lte)]
        start, page = int(pagination_key or 0), 50
        payload = {"data": rows[start:start + page]}
        if start + page < len(rows):
            payload["pagination_key"] = str(start + page)
        return self.reply("contracts", payload)

    def get_option_snapshot(self, symbols, category):
        assert category == "US_OPTION" and len(symbols) <= 20
        stamp = self.millis(self.quote_age)
        return self.reply("option snapshot", [
            {"symbol": s, "price": "0.29", "bid": self.books[s][0], "ask": self.books[s][1], "quote_time": stamp,
             "last_trade_time": stamp, "volume": "10", "open_interest": "20"} for s in symbols if s in self.books], symbols)

    def get_snapshot(self, symbols, category):
        assert (symbols, category) == (["SPY"], "US_ETF")
        return self.reply("stock snapshot", [
            {"symbol": "SPY", "price": self.spot, "bid": "700.00", "ask": "700.20", "volume": "1000",
             "last_trade_time": self.millis(2)}])

    def get_quotes(self, symbol, category, depth):
        return self.reply("stock depth", {
            "symbol": symbol, "quote_time": self.millis(self.quote_age),
            "bids": [{"price": "700.05", "size": "1"}], "asks": [{"price": "700.15", "size": "1"}]})

    def get_batch_history_bar(self, symbols, category, timespan, count, trading_sessions=None):
        rows = self.daily if timespan == "D" else self.minute
        return self.reply("bars", {"result": [{"symbol": symbols[0], "result": rows}]}, timespan, trading_sessions)

    # orders

    def preview_order(self, account_id, orders):
        return self.reply("preview", self.preview, orders)

    def place_order(self, account_id, orders):
        self.calls.append(("place", orders))
        order, = orders
        failure = self.fail.get("place")
        if failure is None or failure.http_status is None or failure.http_status >= 500 or failure.http_status == 408:
            leg = order["legs"][0]
            self.orders[order["client_order_id"]] = {
                "client_order_id": order["client_order_id"], "order_id": "W1", "symbol": order["symbol"],
                "side": order["side"], "status": "SUBMITTED", "order_type": order["order_type"],
                "instrument_type": "OPTION", "total_quantity": order["quantity"], "filled_quantity": "0",
                "filled_price": "0", "limit_price": order["limit_price"], "position_intent": order["position_intent"],
                "place_time": int(self.now * 1000), "legs": [dict(leg)]}
            if self.fill_on_place:
                self.fill(order["client_order_id"], self.fill_quantity)
        if failure:
            raise failure
        return SimpleNamespace(status_code=200, json=lambda: {"client_order_id": order["client_order_id"], "order_id": "W1"})

    def fill(self, order_id, quantity=None):
        order = self.orders[order_id]
        total = int(order["total_quantity"])
        quantity = total if quantity is None else quantity
        order.update(filled_quantity=str(quantity), filled_price=order["limit_price"], filled_time=int(self.now * 1000),
                     status="FILLED" if quantity == total else "PARTIAL_FILLED")

    def cancel_order(self, account_id, order_id):
        response = self.reply("cancel", {"client_order_id": order_id}, order_id)
        if not self.ignore_cancel:
            self.orders[order_id]["status"] = "CANCELLED"
        return response

    def get_order_detail(self, account_id, order_id):
        self.calls.append(("order detail", order_id))
        self._fail("order detail")
        if order_id not in self.orders:
            raise SdkError(417, "OPENAPI_PARAM_ERR")
        payload = {"client_order_id": order_id, "combo_type": "NORMAL", "orders": [dict(self.orders[order_id])]}
        return SimpleNamespace(status_code=200, json=lambda: payload)

    def _groups(self, rows):
        return {"data": [{"combo_type": "NORMAL", "orders": [row]} for row in rows if row["client_order_id"] not in self.hidden]}

    def list_order_open(self, account_id, pagination_key=None):
        working = [row for row in self.orders.values() if row["status"] in ("PENDING", "SUBMITTED", "PARTIAL_FILLED")]
        return self.reply("open orders", self._groups(working))

    def list_order_history(self, account_id, start_time=None, end_time=None, pagination_key=None):
        assert start_time.endswith("Z") and end_time.endswith("Z")
        return self.reply("order history", self._groups(self.orders.values()), start_time)
