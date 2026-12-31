"""Offline Webull single-leg option request construction.

No network calls. These payloads are for future preview/integration testing.
HawkBot must reconcile orders and positions before using a submission API.
"""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import re
from zoneinfo import ZoneInfo


def build_limit_option_order(contract, *, intent, quantity, limit_price,
                             client_order_id, max_cost=None, estimated_fees=None, today=None):
    """Convert a compact OCC contract symbol to a Webull V3 option payload.

    For buys, a hard maximum cost and a known fee estimate are required;
    quantity is in contracts, each assumed to have the standard 100 multiplier.
    Only standard unadjusted US equity/ETF contracts are supported by this
    preparatory helper. The caller must verify the deliverable/multiplier
    against the broker's contract reference before submitting.

    Expired contracts are refused; today defaults to the New York date.
    """
    match = re.fullmatch(r"([A-Z]{1,6})([0-9]{6})([CP])([0-9]{8})",
                         contract if isinstance(contract, str) else "")
    if not match:
        raise ValueError("Invalid or nonstandard OCC option symbol")
    underlying, expiration, kind, strike = match.groups()
    expiry = date(2000 + int(expiration[:2]), int(expiration[2:4]), int(expiration[4:]))
    if expiry < (today or datetime.now(ZoneInfo("America/New_York")).date()):
        raise ValueError("Contract has expired")
    if int(strike) <= 0:
        raise ValueError("Invalid strike")
    if intent not in ("BUY_TO_OPEN", "SELL_TO_CLOSE"):
        raise ValueError("Only long option entry and closure supported")
    if type(quantity) is not int or quantity <= 0:
        raise ValueError("Invalid contract quantity")
    if not isinstance(client_order_id, str) or not re.fullmatch(r"[A-Za-z0-9]{1,32}", client_order_id):
        raise ValueError("Invalid client order ID")
    try:
        price = Decimal(str(limit_price))
        if not price.is_finite() or price <= 0 or price != price.quantize(Decimal("0.01")):
            raise ValueError("Invalid limit price")
        if intent == "BUY_TO_OPEN":
            cap = Decimal(str(max_cost))
            fees = Decimal(str(estimated_fees))
            if not cap.is_finite() or not fees.is_finite() or cap <= 0 or fees < 0:
                raise ValueError("Invalid maximum cost or fee estimate")
            if price * 100 * quantity + fees > cap:
                raise ValueError("Order exceeds maximum cost")
    except (InvalidOperation, TypeError):
        raise ValueError("Invalid monetary input") from None
    side = "BUY" if intent == "BUY_TO_OPEN" else "SELL"
    return {
        "client_order_id": client_order_id,
        "combo_type": "NORMAL",
        "order_type": "LIMIT",
        "quantity": str(quantity),
        "limit_price": format(price, ".2f"),
        "option_strategy": "SINGLE",
        "side": side,
        "time_in_force": "DAY",
        "entrust_type": "QTY",
        "position_intent": intent,
        "legs": [{
            "side": side, "quantity": str(quantity), "symbol": underlying,
            "strike_price": format(Decimal(strike) / 1000, "f"),
            "option_expire_date": expiry.isoformat(), "instrument_type": "OPTION",
            "option_type": "CALL" if kind == "C" else "PUT", "market": "US",
        }],
    }
