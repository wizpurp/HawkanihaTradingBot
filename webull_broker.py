"""Webull behind the same requests and responses HawkBot already uses for Tradier.

BrokerGateway hands Webull connections to WebullAdapter.request(), which returns
Tradier-shaped responses so the strategies, budgets, stops and exit tracking in
dashboard.py run unchanged. Anything Webull does not report stays missing; it is
never estimated, so the existing guards fail closed.

Every HawkBot order here is a LIMIT order: Webull's documentation disagrees about
whether options accept MARKET orders.
"""
import base64
import collections
import hashlib
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from zoneinfo import ZoneInfo

from broker_connection import BrokerConnectionError, Connection, number
from webull_connection import (
    ENDPOINTS, ETF_SYMBOLS, TRADING_CLASSES, WebullConnectionError,
    _accounts, _read, open_sdk, resolve_webull_connection,
)
from webull_option_order import build_limit_option_order

# Submitting to a real-money Webull account needs a deliberate code change after
# sandbox verification. Balances, positions and quotes work without it.
LIVE_ORDERS_ENABLED = False

NEW_YORK = ZoneInfo("America/New_York")
OCC = re.compile(r"([A-Z]{1,6})([0-9]{6})([CP])([0-9]{8})")
EXIT_TAG = "hkexit-"           # dashboard.EXIT_INTENT_TAG_PREFIX
EXIT_ID, BUY_ID = "hkx", "hkb"  # client_order_id prefixes; Webull allows 32 characters

# Documented Webull limits: calls per seconds, as (sandbox, live).
MARKET_DATA_LIMIT = ((30, 60), (300, 60))
LIMITS = {
    "accounts": ((10, 30), (10, 30)),
    "balance": ((2, 2), (2, 2)), "positions": ((2, 2), (2, 2)), "open orders": ((2, 2), (2, 2)),
    "order history": ((2, 2), (2, 2)), "order detail": ((2, 2), (2, 2)),
    "contracts": ((30, 60), (60, 60)),
    "stock snapshot": MARKET_DATA_LIMIT, "stock depth": MARKET_DATA_LIMIT,
    "option snapshot": MARKET_DATA_LIMIT, "bars": MARKET_DATA_LIMIT,
}
MAX_THROTTLE_WAIT = 2.5
CONNECT_RETRY_SECONDS = 60
TOKEN_WAIT_SECONDS = 10
SANDBOX_QUOTE_CACHE_SECONDS = 4  # Sandbox data is about 15 minutes delayed anyway.
CHAIN_CACHE_SECONDS = 5
CHAIN_STRIKES_EACH_SIDE = 30
SNAPSHOT_BATCH = 20
MAX_PAGES = 20
BUY_FILL_SECONDS = 5     # Then the unfilled remainder of a buy is cancelled...
BUY_CANCEL_SECONDS = 5   # ...and the cancellation must be confirmed within this.
UNRESOLVED_BUY_SECONDS = 60
POSITION_LAG_SECONDS = 60
BUY_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "webull_unresolved_buys.json")
EXIT_PRICE_CUSHION = Decimal("0.05")
PENNY_SYMBOLS = frozenset({"SPY", "QQQ", "IWM"})  # One-cent option ticks at every price.

STATUSES = {"PENDING": "open", "SUBMITTED": "open", "PARTIAL_FILLED": "partially_filled",
            "FILLED": "filled", "CANCELLED": "canceled", "FAILED": "rejected"}
FINISHED = frozenset({"filled", "canceled", "rejected"})


@dataclass(frozen=True)
class WebullAccount(Connection):
    """account is the account number; token holds the app secret."""
    broker = "webull"
    app_key: str = field(repr=False)

    @property
    def url(self):
        return "https://" + ENDPOINTS[self.environment]

    @property
    def key(self):
        parts = ("webull", self.environment, self.account, self.app_key, self.token)
        return hashlib.sha256(":".join(parts).encode()).hexdigest()


def resolve_webull_account(environment, environ):
    credentials = resolve_webull_connection(environment, environ)
    account = environ.get(f"WEBULL_{environment.upper()}_ACCOUNT_NUMBER", "").strip()
    if not account:
        raise WebullConnectionError("Webull account number is not configured")
    return WebullAccount(environment, account, credentials.app_secret, credentials.app_key)


class Response:
    """The parts of requests.Response that HawkBot reads."""

    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self.text = json.dumps(payload)

    def json(self):
        return json.loads(self.text)


class Session:
    def __init__(self, connection, trade, data, account_id):
        self.connection = connection
        self.trade = trade
        self.data = data
        self.account_id = account_id


def order_rejected(reason):
    """The order was definitely not accepted."""
    return Response({"order": {"status": "rejected", "reason_description": str(reason)}})


def definitely_refused(error):
    """A 4xx reply means no order exists. A timeout, 5xx or unreadable reply proves nothing."""
    return error.status is not None and 400 <= error.status < 500 and error.status != 408


def client_order_id(side, tag=None):
    """Exit tags carry a 32-digit hex intent id and must survive a round trip."""
    if side == "buy_to_open":
        return BUY_ID + uuid.uuid4().hex[:29]
    intent = str(tag or "")
    intent = intent[len(EXIT_TAG):] if intent.startswith(EXIT_TAG) else ""
    if not re.fullmatch(r"[0-9a-f]{32}", intent):
        raise ValueError("Webull exits need a HawkBot exit tag")
    return EXIT_ID + base64.b32encode(bytes.fromhex(intent)).decode().rstrip("=").lower()


def exit_tag(order_id):
    body = order_id[len(EXIT_ID):] if order_id.startswith(EXIT_ID) else ""
    if not re.fullmatch(r"[a-z2-7]{26}", body):
        return ""
    return EXIT_TAG + base64.b32decode(body.upper() + "======").hex()


def parse_time(value):
    text = str(value or "").replace("Z", "+0000")
    for pattern in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            pass
    raise WebullConnectionError("Unrecognized Webull timestamp")


def rows_of(payload, key="data"):
    rows = payload.get(key) if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise WebullConnectionError("Unexpected Webull response")
    return rows


def occ_symbol(row):
    """Contract symbol of an option leg or position. Webull may report only its parts."""
    symbol = str(row.get("symbol") or "").replace(" ", "")
    if OCC.fullmatch(symbol):
        return symbol
    try:
        expiry = date.fromisoformat(row["option_expire_date"]).strftime("%y%m%d")
        kind = {"CALL": "C", "PUT": "P"}[row["option_type"]]
        strike = Decimal(str(row.get("option_exercise_price") or row["strike_price"])) * 1000
        result = f"{symbol}{expiry}{kind}{int(strike):08d}"
        if strike == int(strike) and OCC.fullmatch(result):
            return result
    except (KeyError, TypeError, ValueError, ArithmeticError):
        pass
    raise WebullConnectionError("Webull option contract could not be identified")


def category(symbol):
    return "US_ETF" if symbol in ETF_SYMBOLS else "US_STOCK"


def collection(name, item, rows):
    return Response({name: {item: rows} if rows else "null"})


def exit_limit_price(symbol, bid):
    """A sell limit a little under the bid, so a slipping market can still fill it.

    The exchange still fills at the best available bid; this is only the floor.
    """
    bid = Decimal(str(bid))
    root = OCC.fullmatch(symbol).group(1)
    tick = Decimal("0.01") if root in PENNY_SYMBOLS else Decimal("0.05") if bid < 3 else Decimal("0.10")
    floor = bid * (1 - EXIT_PRICE_CUSHION)
    price = (floor / tick).to_integral_value(ROUND_DOWN) * tick
    return price if price > 0 and price >= bid * Decimal("0.9") else bid


class WebullAdapter:
    def __init__(self, open_client=open_sdk, clock=time.time, sleep=time.sleep, state_file=BUY_STATE_FILE):
        self.open_client = open_client
        self.clock = clock
        self.sleep = sleep
        self.lock = threading.RLock()
        self.sessions = {}
        self.failures = {}
        self.calls = collections.defaultdict(collections.deque)
        self.cache = {}
        self.permissions = {}
        self.recent_buys = {}
        self.settle_checked = {}
        self.state_file = state_file
        self.unresolved_buys = None  # Loaded from state_file when first needed.

    # -- connection -----------------------------------------------------------------

    def _throttle(self, connection, name):
        calls, seconds = LIMITS[name][connection.environment == "live"]
        with self.lock:
            recent = self.calls[connection.key, name]
            now = self.clock()
            while recent and now - recent[0] >= seconds:
                recent.popleft()
            wait = seconds - (now - recent[0]) if len(recent) >= calls else 0
            if wait > MAX_THROTTLE_WAIT:
                raise WebullConnectionError(f"Webull {name} request limit reached")
            if wait > 0:
                self.sleep(wait)
                recent.popleft()
            recent.append(self.clock())

    def _call(self, connection, name, function, *args, **kwargs):
        if name == "place" and connection.environment != "sandbox" and not LIVE_ORDERS_ENABLED:
            raise WebullConnectionError("Webull live orders are not enabled in this version", 403)
        if name in LIMITS:
            self._throttle(connection, name)
        try:
            return _read(lambda: function(*args, **kwargs))
        except WebullConnectionError as error:
            if error.status == 401:
                self.sessions.pop(connection.key, None)  # Authenticate again next time.
            if "NOT_OPEN_OPTION" in (error.code or ""):
                self.permissions[connection.key] = "DENIED"
            raise

    def _accounts(self, connection, trade):
        rows = _accounts(self._call(connection, "accounts", trade.account_v2.get_account_list))
        matches = [row for row in rows if str(row.get("account_number", "")) == connection.account]
        if len(matches) != 1:
            raise WebullConnectionError("Webull account identity could not be verified")
        if matches[0].get("account_class") not in TRADING_CLASSES:
            raise WebullConnectionError("Selected Webull account cannot trade US options")
        return str(matches[0]["account_id"])

    def session(self, connection):
        with self.lock:
            current = self.sessions.get(connection.key)
            if current:
                return current
            failed_at, failure = self.failures.get(connection.key, (None, None))
            if failure and self.clock() - failed_at < CONNECT_RETRY_SECONDS:
                raise failure  # Each attempt can send the account owner a 2FA request.
            try:
                credentials = resolve_webull_connection(connection.environment, {
                    f"WEBULL_{connection.environment.upper()}_APP_KEY": connection.app_key,
                    f"WEBULL_{connection.environment.upper()}_APP_SECRET": connection.token})
                trade, data = self.open_client(credentials, with_market_data=True,
                                               token_wait_seconds=TOKEN_WAIT_SECONDS)
                current = Session(connection, trade, data, self._accounts(connection, trade))
            except WebullConnectionError as error:
                self.failures[connection.key] = (self.clock(), error)
                raise
            self.failures.pop(connection.key, None)
            self.sessions[connection.key] = current
            return current

    def request(self, connection, method, path, *, params=None, data=None, before_submit=None, **_):
        params = params or {}
        orders = "/accounts/{account}/orders"
        if method == "POST" and path == orders:
            return self.submit(connection, data or {}, before_submit)
        session = self.session(connection)
        if path.startswith(orders + "/") and method in ("GET", "DELETE"):
            order_id = path[len(orders) + 1:]
            if method == "DELETE":
                return self.cancel(session, order_id)
            order = self.order_detail(session, order_id)
            return Response({"order": order}) if order else Response({}, 404)
        routes = {
            orders: lambda: collection("orders", "order", self.orders(session, params.get("exitTag")) if int(params.get("page", 1)) == 1 else []),
            "/accounts/{account}/positions": lambda: collection("positions", "position", self.positions(session)),
            "/markets/quotes": lambda: self.quotes(session, params["symbols"].split(",")),
            "/markets/options/expirations": lambda: collection("expirations", "date", self.expirations(session, params["symbol"])),
            "/markets/options/chains": lambda: collection("options", "option", self.chain(session, params["symbol"], params["expiration"])),
            "/markets/history": lambda: collection("history", "day", self.daily_bars(session, params)),
            "/markets/timesales": lambda: collection("series", "data", self.minute_bars(session, params)),
        }
        if method != "GET" or path not in routes:
            raise WebullConnectionError("Not supported for Webull")
        return routes[path]()

    def _cached(self, key, seconds, load):
        stored = self.cache.get(key)
        if stored and 0 <= self.clock() - stored[0] < seconds:
            return stored[1]
        value = load()
        now = self.clock()
        self.cache = {k: v for k, v in self.cache.items() if now - v[0] < 86400}
        self.cache[key] = (now, value)
        return value

    # -- 1. balances, buying power, options permission --------------------------------

    def fetch_account(self, connection):
        """Same contract as BrokerGateway.fetch_account."""
        session = self.session(connection)
        if self._accounts(connection, session.trade) != session.account_id:
            raise WebullConnectionError("Webull account identity changed")
        values = self.balances(session)
        pending = sum(order["status"] not in FINISHED for order in self.open_orders(session))
        return values, pending

    def balances(self, session):
        payload = self._call(session.connection, "balance",
                             session.trade.account_v2.get_account_balance, session.account_id)
        if not isinstance(payload, dict):
            raise WebullConnectionError("Unexpected Webull balance response")
        usd = [row for row in rows_of(payload, "account_currency_assets") if row.get("currency") == "USD"]
        if len(usd) != 1:
            raise WebullConnectionError("Webull USD balance unavailable")
        usd = usd[0]
        options_power = number(usd.get("option_buying_power"))
        return {
            # Only Webull's own option buying power may fund an entry; None blocks it.
            "entry_buying_power": options_power,
            "total_account_value": number(payload.get("total_net_liquidation_value")),
            "cash": number(payload.get("total_cash_balance")),
            "settled_cash": number(usd.get("settled_cash")),
            "options_buying_power": options_power,
            "cash_available": None,  # Tradier's field; Webull has no equivalent.
            "positions_value": number(payload.get("total_market_value")),
            "unrealized_pnl": number(payload.get("total_unrealized_profit_loss")),
        }

    def options_permission(self, connection):
        """Webull's API has no permission field. Only observed evidence is reported."""
        return self.permissions.get(connection.key, "UNKNOWN")

    def positions(self, session):
        payload = self._call(session.connection, "positions",
                             session.trade.account_v2.get_account_position, session.account_id)
        result = []
        for row in rows_of(payload):
            quantity, cost = number(row.get("quantity")), number(row.get("cost_price"))
            if quantity is None or cost is None:
                raise WebullConnectionError("Incomplete Webull position")
            symbol, multiplier = str(row.get("symbol") or ""), 1
            if row.get("instrument_type") == "OPTION":
                legs = row.get("legs") or [row]
                if len(legs) != 1:
                    raise WebullConnectionError("Multi-leg Webull option positions are not supported")
                symbol = occ_symbol(legs[0])
                multiplier = number(legs[0].get("option_contract_multiplier")) or 100
                if quantity:
                    self.permissions[session.connection.key] = "CONFIRMED"
            elif not symbol:
                raise WebullConnectionError("Incomplete Webull position")
            if quantity:
                result.append({"symbol": symbol, "quantity": quantity,
                               "cost_basis": round(cost * quantity * multiplier, 2)})
        return result

    # -- 2. contracts, quotes and bars ------------------------------------------------

    def contracts(self, session, **filters):
        rows, key = [], None
        for _ in range(MAX_PAGES):
            page = self._call(session.connection, "contracts", session.data.instrument.list_option_contracts,
                              status="LISTING", pagination_key=key, **filters)
            rows += rows_of(page)
            key = page.get("pagination_key") if isinstance(page, dict) else None
            if not key:
                return rows
        raise WebullConnectionError("Webull contract list too long to read completely")

    @staticmethod
    def standard(row, underlying):
        """An ordinary 100-share contract on this symbol that can be opened and closed."""
        match = OCC.fullmatch(str(row.get("symbol") or ""))
        return bool(match and match.group(1) == underlying == row.get("underlying_symbol")
                    and row.get("status") == "LISTING" and row.get("tradable_status") == "OC"
                    and number(row.get("multiplier")) == 100 and row.get("currency", "USD") == "USD"
                    and row.get("def_type", "STANDARD") == "STANDARD")

    def last_price(self, session, symbol):
        price = number(self.stock_snapshot(session, symbol).get("price"))
        if price is None or price <= 0:
            raise WebullConnectionError("Webull underlying price unavailable")
        return price

    def expirations(self, session, symbol):
        today = self._today()

        def load():
            # Every expiration lists strikes near the money, so a narrow band finds them all.
            price = self.last_price(session, symbol)
            band = max(5, price * 0.02)
            rows = self.contracts(session, underlying_symbols=symbol, option_type="CALL",
                                  strike_price_gte=f"{max(0, price - band):.2f}", strike_price_lte=f"{price + band:.2f}")
            dates = sorted({row["expiration_date"] for row in rows if self.standard(row, symbol)
                            and date.fromisoformat(row["expiration_date"]) >= today})
            if not dates:
                raise WebullConnectionError("Webull returned no expirations")
            return dates

        return self._cached((session.connection.key, "expirations", symbol, today), 86400, load)

    def chain(self, session, symbol, expiration):
        def load():
            price = self.last_price(session, symbol)
            rows = [row for row in self.contracts(session, underlying_symbols=symbol, start_date=expiration)
                    if self.standard(row, symbol) and row.get("expiration_date") == expiration]
            strike = lambda row: float(row["strike_price"])
            strikes = sorted({strike(row) for row in rows}, key=lambda value: abs(value - price))
            near = set(strikes[:CHAIN_STRIKES_EACH_SIDE * 2 + 1])
            rows = {row["symbol"]: row for row in rows if strike(row) in near}
            books = self.option_books(session, list(rows))
            return [dict(books[name], strike=strike(row), option_type=row["option_type"].lower(),
                         expiration_date=expiration, underlying=symbol)
                    for name, row in rows.items() if name in books]

        # The bot reads this chain once for calls and once for puts.
        return self._cached((session.connection.key, "chain", symbol, expiration), CHAIN_CACHE_SECONDS, load)

    def option_books(self, session, symbols):
        books = {}
        for start in range(0, len(symbols), SNAPSHOT_BATCH):
            payload = self._call(session.connection, "option snapshot",
                                 session.data.option_market_data.get_option_snapshot,
                                 symbols[start:start + SNAPSHOT_BATCH], "US_OPTION")
            for row in rows_of(payload):
                symbol = str(row.get("symbol") or "")
                if symbol not in symbols:
                    continue
                stamp = row.get("quote_time")
                books[symbol] = {
                    "symbol": symbol, "type": "option",
                    "last": number(row.get("price")), "bid": number(row.get("bid")), "ask": number(row.get("ask")),
                    "bid_date": stamp, "ask_date": stamp, "trade_date": row.get("last_trade_time"),
                    "volume": number(row.get("volume")), "open_interest": number(row.get("open_interest")),
                }
        return books

    def stock_snapshot(self, session, symbol):
        rows = rows_of(self._call(session.connection, "stock snapshot", session.data.market_data.get_snapshot,
                                  [symbol], category(symbol)))
        return next((row for row in rows if row.get("symbol") == symbol), {})

    def stock_book(self, session, symbol):
        row = self.stock_snapshot(session, symbol)
        if not row:
            return None
        book = {"symbol": symbol, "type": "etf" if symbol in ETF_SYMBOLS else "stock",
                "last": number(row.get("price")), "bid": number(row.get("bid")), "ask": number(row.get("ask")),
                "trade_date": row.get("last_trade_time"), "volume": number(row.get("volume")),
                "open": number(row.get("open")), "high": number(row.get("high")), "low": number(row.get("low")),
                "prevclose": number(row.get("pre_close"))}
        # Snapshots do not date the stock bid and ask; only the depth quote does. Without
        # it they stay undated, and the freshness guard refuses to enter.
        try:
            depth = self._call(session.connection, "stock depth", session.data.market_data.get_quotes,
                               symbol, category(symbol), "1")
            bids, asks = rows_of(depth, "bids"), rows_of(depth, "asks")
            if depth.get("symbol") == symbol and depth.get("quote_time") and bids and asks:
                book.update(bid=number(bids[0].get("price")), ask=number(asks[0].get("price")),
                            bid_date=depth["quote_time"], ask_date=depth["quote_time"])
        except (WebullConnectionError, AttributeError) as error:
            book["depth_error"] = str(error)
        return book

    def quotes(self, session, symbols):
        seconds = SANDBOX_QUOTE_CACHE_SECONDS if session.connection.environment == "sandbox" else 0

        def load(symbol):
            if OCC.fullmatch(symbol):
                return self.option_books(session, [symbol]).get(symbol)
            return self.stock_book(session, symbol)

        books = [self._cached((session.connection.key, "quote", symbol), seconds, lambda s=symbol: load(s))
                 for symbol in symbols]
        books = [dict(book) for book in books if book]
        # Like Tradier: one quote is an object, several are a list.
        return Response({"quotes": {"quote": books[0] if len(books) == 1 else books} if books else {}})

    def bars(self, session, symbol, timespan, count, sessions=None):
        payload = self._call(session.connection, "bars", session.data.market_data.get_batch_history_bar,
                             [symbol], category(symbol), timespan, count, trading_sessions=sessions)
        rows = next((row for row in rows_of(payload, "result") if row.get("symbol") == symbol), {"result": []})
        dated = [(parse_time(row.get("time")), {key: number(row.get(key)) for key in ("open", "high", "low", "close", "volume")})
                 for row in rows_of(rows, "result")]
        return sorted(dated, key=lambda item: item[0])

    def daily_bars(self, session, params):
        result = []
        for stamp, bar in self.bars(session, params["symbol"], "D", 20):
            # A bar stamped midnight UTC names that date; otherwise it is a New York time.
            midnight = stamp.astimezone(timezone.utc).time().isoformat() == "00:00:00"
            day = stamp.date() if midnight else stamp.astimezone(NEW_YORK).date()
            if params["start"] <= day.isoformat() <= params["end"]:
                result.append(dict(bar, date=day.isoformat()))
        return result

    def minute_bars(self, session, params):
        result = []
        for stamp, bar in self.bars(session, params["symbol"], "M1", 1000, "PRE,RTH,ATH"):
            local = stamp.astimezone(NEW_YORK)
            if params["start"] <= local.strftime("%Y-%m-%d %H:%M") <= params["end"]:
                result.append(dict(bar, time=local.strftime("%Y-%m-%dT%H:%M:%S")))
        return result

    # -- 3. preview and validation ----------------------------------------------------

    def _prepare(self, session, data):
        """Validate everything that can be checked before an order exists."""
        symbol, side = data.get("option_symbol") or "", data.get("side")
        if data.get("class") != "option" or side not in ("buy_to_open", "sell_to_close"):
            raise ValueError("Only long option entries and exits are supported on Webull")
        quantity = number(data.get("quantity"))
        if not quantity or quantity != int(quantity) or not OCC.fullmatch(symbol):
            raise ValueError("Invalid option order")
        quantity = int(quantity)
        order_id = client_order_id(side, data.get("tag"))
        today = self._today()

        if side == "sell_to_close":
            bid = number(self.option_books(session, [symbol]).get(symbol, {}).get("bid"))
            if bid is None or bid <= 0:
                raise ValueError("No Webull bid to price the exit")
            return order_id, build_limit_option_order(
                symbol, intent="SELL_TO_CLOSE", quantity=quantity, client_order_id=order_id,
                limit_price=exit_limit_price(symbol, bid), today=today)

        blocked = self.settle_buy(session.connection)
        if blocked:
            raise ValueError(blocked)
        bought, when = self.recent_buys.get(session.connection.key, (None, 0))
        if self.clock() - when < POSITION_LAG_SECONDS and not any(
                row["symbol"] == bought for row in self.positions(session)):
            raise ValueError(f"The last Webull buy ({bought}) is not in positions yet")
        if any(order["side"] != "sell_to_close" and order["status"] not in FINISHED and order["class"] == "option"
               for order in self.open_orders(session)):
            raise ValueError("A Webull option buy order is still working")
        root = OCC.fullmatch(symbol).group(1)
        if not any(row.get("symbol") == symbol and self.standard(row, root)
                   for row in self.contracts(session, option_symbols=symbol)):
            raise ValueError("Webull does not list this as a standard, openable contract")
        # The ask that already passed the budget checks is the most this buy can pay.
        price = data.get("price") or self.option_books(session, [symbol]).get(symbol, {}).get("ask")
        price = number(price)
        if price is None or price <= 0:
            raise ValueError("No Webull ask to price the entry")
        power = self.balances(session)["options_buying_power"]
        if power is None or power <= 0:
            raise ValueError("Webull option buying power unavailable")

        def build(fees):
            return build_limit_option_order(
                symbol, intent="BUY_TO_OPEN", quantity=quantity, client_order_id=order_id,
                limit_price=price, max_cost=power, estimated_fees=fees, today=today)

        order = build(0)
        preview = self._call(session.connection, "preview", session.trade.order_v3.preview_order,
                             session.account_id, [order])
        preview = preview if isinstance(preview, dict) else {}
        cost, fees = number(preview.get("estimated_cost")), number(preview.get("estimated_transaction_fee"))
        if cost is None or cost <= 0 or fees is None:
            raise ValueError("Webull preview did not return a cost")
        if cost > power:
            raise ValueError(f"Webull estimated cost {cost:.2f} exceeds option buying power {power:.2f}")
        return order_id, build(fees)

    # Buys whose outcome is not known yet. Saved before each POST so that a crash or
    # restart can neither repeat the buy nor hide it from today's budget.

    @staticmethod
    def _scope(connection):
        """Same account after a credential change; never the account number itself."""
        return f"{connection.environment}:{hashlib.sha256(connection.account.encode()).hexdigest()[:16]}"

    def _unresolved(self):
        if self.unresolved_buys is None:
            try:
                with open(self.state_file, encoding="utf-8") as handle:
                    saved = json.load(handle)
                for entry in saved.values():
                    entry["order_id"], float(entry["submitted"]), date.fromisoformat(entry["day"])
            except FileNotFoundError:
                saved = {}
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                raise WebullConnectionError(f"Saved Webull buy state could not be read ({self.state_file}); new buys are blocked") from None
            self.unresolved_buys = saved
        return self.unresolved_buys

    def _save_unresolved(self, connection, entry):
        """Record (or with None, clear) this account's unresolved buy. True once on disk."""
        updated = dict(self._unresolved())
        updated.pop(self._scope(connection), None)
        if entry:
            updated[self._scope(connection)] = entry
        temporary = self.state_file + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(updated, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.state_file)
        except OSError:
            return False  # Memory still matches the disk, so a block is kept rather than lost.
        self.unresolved_buys = updated
        return True

    def settle_buy(self, connection, every=0):
        """Advance an unresolved buy. Returns why new buys are blocked, or None.

        The bot loop passes `every` so that this does not use up the order lookups exits need.
        """
        entry = self._unresolved().get(self._scope(connection))
        if not entry:
            return None
        if self.clock() - self.settle_checked.get(connection.key, 0) < every:
            return None
        self.settle_checked[connection.key] = self.clock()
        order_id, session = entry["order_id"], self.session(connection)
        order = self.order_detail(session, order_id)
        if order is None:
            # That reply is also Webull's generic parameter error, so check the lists too.
            order = next((row for row in self.orders(session) if row["id"] == order_id), None)
        if order is None:
            if self.clock() - entry["submitted"] < UNRESOLVED_BUY_SECONDS:
                return f"Earlier Webull buy {order_id} is still unconfirmed"
        elif order["status"] not in FINISHED:
            self.cancel(session, order_id)
            return f"Earlier Webull buy {order_id} is still working; cancellation requested"
        elif order["exec_quantity"] is None:
            return f"Earlier Webull buy {order_id} is {order['status']} but its filled quantity is unknown"
        elif order["exec_quantity"] > 0 and entry["day"] == self._today().isoformat():
            return (f"Earlier Webull buy {order_id} filled but was not logged or counted in today's budget. "
                    "Record it in the trade log; new buys resume on the next trading day")
        if not self._save_unresolved(connection, None):
            return "Webull buy state could not be saved"
        return None

    def _today(self):
        return datetime.fromtimestamp(self.clock(), NEW_YORK).date()

    # -- 4. submission, cancellation, fills -------------------------------------------

    def submit(self, connection, data, before_submit=None):
        if connection.environment != "sandbox" and not LIVE_ORDERS_ENABLED:
            return order_rejected("Webull live orders are not enabled in this version")
        try:
            session = self.session(connection)
            order_id, order = self._prepare(session, data)
        except (BrokerConnectionError, ValueError) as error:
            return order_rejected(error)
        if before_submit is not None:
            before_submit()  # The checks above take time; repeat the freshness guard now.

        buying = data["side"] == "buy_to_open"
        if buying and not self._save_unresolved(connection, {
                "order_id": order_id, "submitted": self.clock(), "day": self._today().isoformat()}):
            return order_rejected("Webull buy could not be saved before sending; nothing was sent")
        try:
            self._call(connection, "place", session.trade.order_v3.place_order, session.account_id, [order])
        except WebullConnectionError as error:
            if definitely_refused(error):
                if buying:
                    self._save_unresolved(connection, None)
                return order_rejected(error)
            if not buying:
                raise  # The dashboard keeps its saved intent and reconciles by tag.
        if not buying:
            # Accepted by the gateway only. The dashboard tracks this id to a fill.
            return Response({"order": {"id": order_id, "status": "ok"}})
        return self._finish_buy(session, order_id, data["option_symbol"])

    def _finish_buy(self, session, order_id, symbol):
        """Follow a buy to its end; a resting limit order must not outlive its signal."""
        started, cancel_tried, cancelled = self.clock(), False, False
        while not cancel_tried or self.clock() - started < BUY_FILL_SECONDS + BUY_CANCEL_SECONDS:
            self.sleep(1)
            try:
                order = self.order_detail(session, order_id)
            except WebullConnectionError:
                order = None  # Still unknown. That must not prevent the cancellation below.
            if order and order["status"] in FINISHED and order["exec_quantity"] is not None:
                self._save_unresolved(session.connection, None)
                if order["exec_quantity"] > 0:
                    self.recent_buys[session.connection.key] = (symbol, self.clock())
                    if order["status"] != "filled":
                        # The rest was cancelled, so what was bought is now a complete buy.
                        order = dict(order, status="filled", quantity=order["exec_quantity"], remaining_quantity=0)
                return Response({"order": order})
            if self.clock() - started >= BUY_FILL_SECONDS and not cancelled:
                cancel_tried = True
                try:
                    cancelled = self.cancel(session, order_id).status_code == 200
                except WebullConnectionError:
                    pass
        return Response({"order": {"id": order_id, "status": "unconfirmed"}})

    def cancel(self, session, order_id):
        """Ask for a cancellation. Only the order's later status proves it happened."""
        if not order_id.startswith((EXIT_ID, BUY_ID)):
            return Response({"errors": "Not a HawkBot order"}, 400)
        try:
            self._call(session.connection, "cancel", session.trade.order_v3.cancel_order,
                       session.account_id, order_id)
        except WebullConnectionError as error:
            if definitely_refused(error):
                return Response({"errors": str(error)}, error.status)
            raise
        return Response({"order": {"id": order_id, "status": "ok"}})

    def order_detail(self, session, order_id):
        try:
            payload = self._call(session.connection, "order detail", session.trade.order_v3.get_order_detail,
                                 session.account_id, order_id)
        except WebullConnectionError as error:
            if error.status == 417 and error.code == "OPENAPI_PARAM_ERR":
                return None  # Documented reply for an order that does not exist.
            raise
        found = [row for row in rows_of(payload, "orders") if row.get("client_order_id") == order_id]
        if len(found) != 1:
            raise WebullConnectionError("Unexpected Webull order detail")
        return self.order_row(session, found[0])

    def order_row(self, session, row):
        """One Webull order in Tradier's shape."""
        order_id = str(row.get("client_order_id") or "")
        status = str(row.get("status") or "")
        total, filled = number(row.get("total_quantity")), number(row.get("filled_quantity"))
        opening = row.get("side") == "BUY"
        intent = row.get("position_intent") or ("BUY_TO_OPEN" if opening else "SELL_TO_CLOSE")
        legs = row.get("legs") or []
        option = row.get("instrument_type") == "OPTION"
        if status == "FAILED" and filled:
            status = "CANCELLED"  # Partly filled first; "rejected" would hide the fill.
        try:
            contract = occ_symbol(legs[0]) if option and len(legs) == 1 else None
        except WebullConnectionError:
            contract = None  # Someone's unusual order must not hide every other order.
        if option and filled and opening:
            self.permissions[session.connection.key] = "CONFIRMED"
        return {
            "id": order_id, "tag": exit_tag(order_id), "status": STATUSES.get(status, status.lower() or "unknown"),
            "class": "option" if option else "equity", "symbol": row.get("symbol"),
            "option_symbol": contract,
            "side": intent.lower(), "type": str(row.get("order_type") or "").lower(), "price": number(row.get("limit_price")),
            "quantity": total, "exec_quantity": filled,
            "remaining_quantity": total - filled if total is not None and filled is not None else None,
            "avg_fill_price": number(row.get("filled_price")),
            "create_date": row.get("place_time_at") or row.get("place_time"),
            "transaction_date": row.get("filled_time_at") or row.get("filled_time"),
        }

    def _order_pages(self, session, name, function, **filters):
        orders, key = [], None
        for _ in range(MAX_PAGES):
            page = self._call(session.connection, name, function, session.account_id, pagination_key=key, **filters)
            for group in rows_of(page):
                orders += [self.order_row(session, row) for row in rows_of(group, "orders")]
            key = page.get("pagination_key") if isinstance(page, dict) else None
            if not key:
                return orders
        raise WebullConnectionError("Webull order list too long to read completely")

    def open_orders(self, session):
        return self._order_pages(session, "open orders", session.trade.order_v3.list_order_open)

    def orders(self, session, tag=None):
        """Every order from the current New York day, plus anything still working.

        Lists can lag, so an exit tag is also looked up directly. This needs no
        memory of the submission and therefore still works after a restart.
        """
        now = datetime.fromtimestamp(self.clock(), NEW_YORK)
        stamp = lambda value: value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        found = {order["id"]: order for order in self.open_orders(session)}
        found.update((order["id"], order) for order in self._order_pages(
            session, "order history", session.trade.order_v3.list_order_history,
            start_time=stamp(start), end_time=stamp(now + timedelta(minutes=1))))
        if tag and str(tag).startswith(EXIT_TAG):
            order = self.order_detail(session, client_order_id("sell_to_close", tag))
            if order:
                found[order["id"]] = order
        return list(found.values())
