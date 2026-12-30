"""Phase 1: read-only Webull OpenAPI checks for HawkBot.

The running Tradier gateway is unaffected. No order submission methods exist
in this module. SDK clients are created only when explicitly requested.
"""
import argparse
import json
import os
from pathlib import Path
import re
from dataclasses import dataclass, field
from typing import Mapping

ENDPOINTS = {"sandbox": "api.sandbox.webull.com", "live": "api.webull.com"}


class WebullConnectionError(RuntimeError):
    pass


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


def _read(call, *args):
    """Never print SDK exception messages or raw HTTP error bodies."""
    try:
        response = call(*args)
        status = response.status_code
        if status != 200:
            raise WebullConnectionError(f"Webull request failed (HTTP {status})")
        result = response.json()
    except WebullConnectionError:
        raise
    except Exception:
        raise WebullConnectionError("Webull request or response failed") from None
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
    def connect(cls, connection):
        try:
            from webull.core.client import ApiClient
            from webull.trade.trade_client import TradeClient
            from webull.data.data_client import DataClient
        except ImportError:
            raise WebullConnectionError("Install the official webull-openapi-python-sdk") from None
        try:
            client = ApiClient(connection.app_key, connection.app_secret, "us")
            client.add_endpoint("us", connection.endpoint)
            token_dir = Path.home() / ".hawkaniha-webull" / connection.environment
            token_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            if os.name == "posix":
                token_dir.chmod(0o700)
            client.set_token_dir(str(token_dir))
            return cls(connection, account_client=TradeClient(client).account_v2,
                       market_data=DataClient(client).market_data)
        except Exception:
            raise WebullConnectionError("Webull SDK initialization failed") from None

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
                 "option_level": _enum(row.get("option_level"), {"LV1", "LV2", "LV3", "LV4"}),
                 "account_status": _enum(row.get("account_status"), {"ACTIVE", "CLOSED", "PENDING_CLOSED"})}
                for row in rows
            ],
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
        result = _read(self._market_data.get_batch_history_bar, [symbol], "US_STOCK", "M1", 1)
        return {"symbol": symbol, "bar_response_shape": _shape(result),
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
        gateway = WebullReadOnlyGateway.connect(connection)
        selected = os.environ.get("WEBULL_" + args.environment.upper() + "_ACCOUNT_NUMBER")
        summary = gateway.inspect(selected)
        if args.stock_data:
            summary["stock_data"] = gateway.check_stock_data()
        print(json.dumps(summary, indent=2))
        return 0
    except WebullConnectionError as error:
        print(str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
