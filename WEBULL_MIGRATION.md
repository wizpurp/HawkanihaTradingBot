# HawkBot — Webull connection preparation

This branch adds a standalone, read-only Webull diagnostic and an offline
single-leg option order payload builder. The existing Tradier execution,
dashboard, configuration, data and strategy are unchanged. Nothing on this
branch submits an order or enables Webull trading.

## Account setup

1. Complete the pending bank verification and confirm the intended Webull
   account has long-call/long-put permissions. Verify the cash account
   separately from the margin account.
2. Webull lists a minimum net account value of $100 for its API application
   and reviews eligibility. Confirm approval before connecting.
3. In Webull's Developer Console, create API credentials after approval.
   Keep the App Key, App Secret, verification codes and token files private.
   Configure the broker's IP allowlist for the intended server if applicable.
4. Obtain the required market data entitlements. The OpenAPI data
   subscription is separate from the mobile/desktop quote subscription.
   Confirm both stock/ETF and option data availability.

## Read-only verification

Install the official SDK in the intended Python environment:
```bash
python -m pip install -r requirements-webull.txt
```

Use private environment variables or the bot server's existing protected
.env file. Never commit the actual values. The diagnostic defaults to the
sandbox; the production credentials use a distinct prefix.

```text
WEBULL_SANDBOX_APP_KEY=
WEBULL_SANDBOX_APP_SECRET=
WEBULL_SANDBOX_ACCOUNT_NUMBER=
WEBULL_LIVE_APP_KEY=
WEBULL_LIVE_APP_SECRET=
WEBULL_LIVE_ACCOUNT_NUMBER=
```

The account number is optional for account discovery. When supplied, it must
match a single account in the credential's account list.

```bash
python webull_connection.py --environment sandbox
python webull_connection.py --environment live --stock-data
```

The script prints masked identifiers, known account-type/status/option-level
fields when present, and response field names/types from balance, positions
and historical stock bars. It does not claim that credentials imply options
permission, that cash equals options buying power, or that a bar response is
a fresh quote. SDK authentication may require the account owner's 2FA.
Keep SDK token files outside source control. No live order is necessary to
verify the account connection.

## Remaining integration work

- Confirm actual SDK response shapes, account identity, option permissions,
  buying power, and positions. Check whether endpoint pagination is needed.
- Implement Webull option contract listing, quote snapshots, bars, exchange
  timestamps, entitlements and rate limits. Confirm SPY and locked-option
  bid/ask age independently; preserve the existing five-second entry gate.
- Validate option deliverable and multiplier. Adapt order previews and
  limit-price entries to the existing per-trade and daily cost caps.
- Integrate order status, fill quantities, cancellations and client order ID
  reconciliation. Never retry an uncertain submission blindly.
- Reuse the existing bid-based exit strategy with Webull quote and position
  semantics. Webull does not support native trailing-stop-loss option orders.
- Add broker/account isolation and UI selection, then exercise sandbox
  entry/exit, timeout, partial fills, delayed position reports and restarts
  before enabling live submissions. Confirm no stale Tradier state crosses
  into Webull.

The current helper constructs only request descriptions. Its fee input
must come from a verified preview, and its standard 100-share multiplier
assumption must be confirmed against contract metadata before use. It does
not check exchange price increments. The diagnostic is tested against the real
SDK 3.1.4 with mocked HTTP; real API responses, field names and order
acceptance remain unverified.

## Local test command

```bash
python tests/run_isolated.py tests.test_webull_connection tests.test_webull_option_order tests.test_webull_sdk_contract
```

The SDK contract tests are skipped unless `requirements-webull.txt` is installed.

## Official documentation

- https://www.webull.com/help/faq/10512-Application-Programming-Interfaces-APIs
- https://developer.webull.com/apis/docs/sdk/
- https://developer.webull.com/apis/docs/trade-api/account/
- https://developer.webull.com/apis/docs/trade-api/options/
- https://developer.webull.com/apis/docs/market-data-api/getting-started/
- https://developer.webull.com/apis/docs/reference/option-contract-list/
- https://developer.webull.com/apis/docs/reference/option-snapshot/
