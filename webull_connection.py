"""Phase 1: read-only Webull OpenAPI checks for HawkBot.

The running Tradier gateway is unaffected. No order submission methods exist
in this module. SDK clients are created only when explicitly requested.
"""
import argparse
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import sys
from dataclasses import dataclass, field

from broker_connection import BrokerConnectionError

ENDPOINTS = {"sandbox": "api.sandbox.webull.com", "live": "api.webull.com"}
# Webull lists ETFs under their own market data category.
ETF_SYMBOLS = frozenset({"SPY", "QQQ", "IWM", "DIA"})
# Account classes that can hold US options.
TRADING_CLASSES = frozenset({
    "INDIVIDUAL_CASH", "INDIVIDUAL_MARGIN", "ROTH_IRA", "TRADITIONAL_IRA", "ROLLOVER_IRA",
    "MANAGED_ROTH_IRA", "MANAGED_TRADITIONAL_IRA"})


class WebullConnectionError(BrokerConnectionError):
    """status and code come from Webull; both are None when no reply was received."""

    def __init__(self, message, status=None, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class WebullConnection:
    environment: str
    app_key: str = field(repr=False)
    app_secret: str = field(repr=False)

    @property
    def endpoint(self):
        return ENDPOINTS[self.environment]


def resolve_webull_connection(environment, environ=None):
    environ = os.environ if environ is None else environ
    if environment not in ENDPOINTS:
        raise WebullConnectionError("Invalid Webull environment")
    prefix = "WEBULL_" + environment.upper()
    key = environ.get(prefix + "_APP_KEY", "").strip()
    secret = environ.get(prefix + "_APP_SECRET", "").strip()
    if not key or not secret:
        raise WebullConnectionError("Matching Webull API credentials are missing")
    return WebullConnection(environment, key, secret)


def _sdk_error(error, action):
    """Describe an SDK exception using only its HTTP status and error code.

    The SDK raises on every non-2xx response instead of returning it. Its
    messages can contain account IDs, so they are never repeated.
    """
    status = getattr(error, "http_status", None)
    status = status if type(status) is int else None
    code = getattr(error, "error_code", None)
    code = code if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z_]{2,63}", code) else None
    details = ([f"HTTP {status}"] if status is not None else []) + ([code] if code else [])
    return WebullConnectionError(action + (f" ({', '.join(details)})" if details else ""), status, code)


def _silence_sdk_logging(client):
    """Stop the SDK logging requests to stdout and webull_*_sdk.log.

    Without a configured logger, TradeClient and DataClient install both, and
    failed requests are logged with unmasked account IDs. Registering a
    discarded stream first prevents that.
    """
    client.set_stream_logger(log_level=logging.CRITICAL, stream=io.StringIO())
    # Separate non-propagating logger, used when WEBULL_API_DEBUG=sdk.
    logging.getLogger("webull.core.http.response").setLevel(logging.CRITICAL)


def open_sdk(connection, *, with_market_data=False, token_wait_seconds=None):
    """Authenticate and return (trade_client, data_client or None).

    Each SDK client repeats the token exchange, so the market data client is
    created only when requested. token_wait_seconds limits how long the SDK
    waits for 2FA approval (its default is 5 minutes).
    """
    try:
        from webull.core.client import ApiClient
        from webull.trade.trade_client import TradeClient
        if with_market_data:
            from webull.data.data_client import DataClient
    except ImportError:
        raise WebullConnectionError("Install the official webull-openapi-python-sdk") from None
    try:
        options = {} if token_wait_seconds is None else {"token_check_duration_seconds": token_wait_seconds}
        client = ApiClient(connection.app_key, connection.app_secret, "us", **options)
        _silence_sdk_logging(client)
        client.add_endpoint("us", connection.endpoint)
        # One folder per app key, so a login token is never offered for other credentials.
        key_folder = hashlib.sha256(connection.app_key.encode()).hexdigest()[:12]
        token_dir = Path.home() / ".hawkaniha-webull" / connection.environment / key_folder
        token_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        if os.name == "posix":
            token_dir.chmod(0o700)
        client.set_token_dir(str(token_dir))
        return TradeClient(client), DataClient(client) if with_market_data else None
    except Exception as error:
        if getattr(error, "error_code", None) == "ERROR_INIT_TOKEN":
            raise WebullConnectionError(
                "Webull token is not verified; approve the 2FA request and retry") from None
        raise _sdk_error(error, "Webull SDK initialization failed") from None


def _read(call, *args):
    """Never print SDK exception messages or raw HTTP error bodies."""
    try:
        response = call(*args)
        status = response.status_code
        if status != 200:
            raise WebullConnectionError(f"Webull request failed (HTTP {status})", status)
        result = response.json()
    except WebullConnectionError:
        raise
    except Exception as error:
        raise _sdk_error(error, "Webull request or response failed") from None
    if not isinstance(result, (dict, list)):
        raise WebullConnectionError("Unexpected Webull response")
    return result


def _accounts(payload):
    # Accept an array or an explicit data/accounts array. Any other shape fails.
    if isinstance(payload, dict):
        payload = payload.get("data", payload.get("accounts"))
    if not isinstance(payload, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("account_id"), (str, int))
        or isinstance(row.get("account_id"), bool) or not str(row["account_id"]).strip()
        for row in payload
    ):
        raise WebullConnectionError("Unrecognized Webull account list")
    ids = [str(row["account_id"]) for row in payload]
    if len(set(ids)) != len(ids):
        raise WebullConnectionError("Duplicate Webull account IDs")
    return payload


def _mask(value):
    return ("****" + str(value)[-4:] if len(str(value)) > 4 else "****") if value else None


def _enum(value, allowed):
    return value if isinstance(value, str) and value in allowed else None


def _shape(payload, depth=0):
    """Report field names and types, without returning balances, IDs or secrets."""
    if depth >= 5:
        return type(payload).__name__
    if isinstance(payload, dict):
        return {key: _shape(value, depth + 1) for key, value in payload.items()
                if isinstance(key, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", key)}
    if isinstance(payload, list):
        return [_shape(payload[0], depth + 1)] if payload else []
    return type(payload).__name__


class WebullReadOnlyGateway:
    def __init__(self, connection, *, account_client, market_data=None):
        self.connection = connection
        self._account_client = account_client
        self._market_data = market_data

    @classmethod
    def connect(cls, connection, *, with_market_data=False):
        trade, data = open_sdk(connection, with_market_data=with_market_data)
        return cls(connection, account_client=trade.account_v2,
                   market_data=data.market_data if data else None)

    def inspect(self, account_number=None):
        rows = _accounts(_read(self._account_client.get_account_list))
        summary = {
            "broker": "webull",
            "environment": self.connection.environment,
            "account_list_reachable": True,
            "accounts": [
                {"masked_account": _mask(row.get("account_number")),
                 "masked_api_id": _mask(row["account_id"]),
                 "account_type": _enum(row.get("account_type"), {"CASH", "MARGIN"}),
                 "account_class": _enum(row.get("account_class"), TRADING_CLASSES | {"FUTURES", "CRYPTO", "EVENTS_CASH"})}
                for row in rows
            ],
            "options_permission": "NOT REPORTED BY WEBULL API; confirm in the Webull app",
            "order_submission_enabled": False,
        }
        if account_number is not None:
            if not str(account_number).strip():
                raise WebullConnectionError("Account number must be explicit")
            matches = [row for row in rows if str(row.get("account_number", "")) == str(account_number)]
            if len(matches) != 1:
                raise WebullConnectionError("Selected Webull account could not be uniquely verified")
            selected = matches[0]
            account_id = str(selected["account_id"])
            balance = _read(self._account_client.get_account_balance, account_id)
            positions = _read(self._account_client.get_account_position, account_id)
            summary.update(selected_account=_mask(account_number),
                           balance_response_shape=_shape(balance),
                           positions_response_shape=_shape(positions))
        return summary

    def check_stock_data(self, symbol="SPY"):
        if self._market_data is None:
            raise WebullConnectionError("Market data client is unavailable")
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.]{0,9}", symbol):
            raise WebullConnectionError("Invalid stock symbol")
        category = "US_ETF" if symbol in ETF_SYMBOLS else "US_STOCK"
        result = _read(self._market_data.get_batch_history_bar, [symbol], category, "M1", 1)
        return {"symbol": symbol, "category": category, "bar_response_shape": _shape(result),
                "freshness_verified": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only Webull API diagnostic. Does not trade.")
    parser.add_argument("--environment", choices=ENDPOINTS, default="sandbox")
    parser.add_argument("--stock-data", action="store_true")
    args = parser.parse_args(argv)
    try:
        from dotenv import load_dotenv
    except ImportError:
        load_dotenv = None
    if load_dotenv:
        load_dotenv()
    try:
        connection = resolve_webull_connection(args.environment)
        print("Connecting; the SDK may wait up to 5 minutes for 2FA approval.", file=sys.stderr)
        gateway = WebullReadOnlyGateway.connect(connection, with_market_data=args.stock_data)
        # Blank, as in the .env template, means discovery only.
        selected = os.environ.get("WEBULL_" + args.environment.upper() + "_ACCOUNT_NUMBER", "").strip() or None
        summary = gateway.inspect(selected)
        if args.stock_data:
            summary["stock_data"] = gateway.check_stock_data()
        print(json.dumps(summary, indent=2))
        return 0
    except WebullConnectionError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
