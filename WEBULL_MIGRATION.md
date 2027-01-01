# HawkBot on Webull

Webull can be selected in Settings next to Tradier. Tradier stays the default,
and its orders, saved exit state and settings are unchanged.

**Status: tested only against mocked responses built from Webull's documentation
and the real SDK 3.1.4. Nothing has run against a real Webull account, sandbox
or live.** Webull live orders are switched off in code
(`LIVE_ORDERS_ENABLED` in `webull_broker.py`), and Settings refuses to enable
the bot on Webull live.

## How it works

`webull_broker.py` answers the same requests HawkBot already sends to Tradier
and returns the same response shapes. Strategies, budgets, stops, exit tracking
and recovery therefore run through the existing code.

| Part | Behaviour |
| --- | --- |
| Balances | USD figures from Webull. Entries may use only Webull's `option_buying_power`; if it is missing, entries are blocked. |
| Options permission | Webull's API does not report it. Shown as UNKNOWN until an option position or fill confirms it, or Webull rejects an order because options are not open. |
| Contracts | Only listed, openable, standard 100-share contracts. The chain covers the 61 strikes nearest the underlying price. |
| Quotes | Option bid/ask time comes from the option snapshot, SPY bid/ask time from the depth quote. An undated quote fails the freshness check. |
| Entries | Limit order at the ask that passed the budget checks, after Webull's own preview. Unfilled after 5 seconds: cancelled. Partly filled: the rest is cancelled and only the bought quantity is logged. |
| Exits | Limit order up to 5% under the bid, so a falling market can still fill it. Unfilled after 5 seconds: cancelled, and the stop is armed again. |
| Uncertain orders | Never resent. Buys are saved to disk before sending and block new ones, across restarts, until resolved. Exits are looked up by their client order ID. |
| Broker switch | Needs no open positions or orders, and a validated Webull account. Turns the bot and automatic entries off. |

Orders are limits because Webull's pages disagree on whether options accept
market orders.

If an uncertain buy later turns out to have filled, new buys stay blocked for the
rest of that trading day, because today's budget does not include it. Stops still
manage the position.

An uncertain exit is never sent again while it might exist. Only when Webull's
direct lookup and its order lists all show no such order three times, at least
30 seconds later, and the position is unchanged, may a stop send a new exit.

Leaving Webull also needs a working Webull connection. If access is lost while
Webull is selected, check positions in the Webull app, then set `"broker"` to
`"tradier"` and `"bot_enabled"` to `false` in `config.json` with HawkBot stopped.

## Setup

1. In the Webull app, confirm the account may buy calls and puts.
2. Get API access and create credentials in Webull's Developer Console.
3. Subscribe to the OpenAPI stock and option (OPRA) market data. It is separate
   from the app's quote subscription.
4. Install the SDK:

   ```bash
   python -m pip install -r requirements-webull.txt
   ```

5. Put the `WEBULL_SANDBOX_*` values from `.env.example` in the private `.env`.
   Never commit them.
6. Run the read-only check first. It waits up to 5 minutes for the 2FA approval;
   the dashboard waits only 10 seconds and retries after a minute.

   ```bash
   python webull_connection.py --environment sandbox --stock-data
   ```

## To confirm in the sandbox before any live use

Step-by-step: `WEBULL_SANDBOX_CHECKLIST.md`.

- `cost_price` is per share, not per contract. Stops and P/L depend on it.
- Real field names, position and order shapes, and list delays match the documentation.
- Entry, exit, partial fill, cancel, timeout and restart all behave as mocked.
- Minute-bar timestamps mark the start of the minute, and daily bars carry the right date.
- Marketable limit exits fill quickly enough, and prices land on accepted ticks.
- Request limits hold with the dashboard open. Sandbox market data allows 30
  requests a minute and is about 15 minutes delayed.
- ETFs other than SPY, QQQ, IWM and DIA are requested as stocks and may not quote.

## Tests

```bash
python tests/run_isolated.py
```

The real-SDK tests are skipped unless `requirements-webull.txt` is installed.

## Webull documentation

- https://developer.webull.com/apis/docs/sdk/
- https://developer.webull.com/apis/docs/trade-api/options/
- https://developer.webull.com/apis/docs/trade-api/faq/
- https://developer.webull.com/apis/docs/rate-limits/
