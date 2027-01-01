# Webull sandbox validation — for Pearl

Use the sandbox only. Everything here is paper money. Stop at the first
unexpected result and report it. Live Webull orders stay disabled in code.

**Before starting (needs Pearl)**

- [ ] Webull OpenAPI access approved, and sandbox app key and secret created.
- [ ] Decide on the OpenAPI stock and option (OPRA) market data, which may cost
      money. Nothing has been subscribed.
- [ ] `WEBULL_SANDBOX_*` values placed in a private `.env` on a test machine, not
      the live server and not in Git.
- [ ] Sandbox account has no multi-leg option positions; HawkBot cannot read them.

**Read only**

1. [ ] `python webull_connection.py --environment sandbox --stock-data` succeeds.
       Approve the 2FA request if asked.
2. [ ] Select Webull + Sandbox in Settings. The bot turns itself off.
3. [ ] Account value, cash and options buying power match Webull.
4. [ ] SPY and one option show a bid, an ask and a broker time.

**One contract, bot off**

5. [ ] Buy one cheap contract. HawkBot shows one order, and Webull shows the same one.
6. [ ] **Entry price matches.** A $0.30 contract must show about $30 of cost, not
       $0.30 or $3,000. Stops depend on this. Stop here if it is wrong.
7. [ ] Sell it. One sell order, position closed, one row in the trade log.

**Failure cases (with a developer)**

8. [ ] An unfilled buy is cancelled after about 5 seconds.
9. [ ] An unfilled sell is cancelled, the position stays, and the stop re-arms.
10. [ ] A partly filled order logs only the filled quantity.
11. [ ] Cut the network just after a buy, restart, and confirm no second order appears.
12. [ ] The same for a sell.
13. [ ] Switching to Tradier is refused while a position or order is open.

**Bot on, sandbox only**

14. [ ] One full session with one contract and the normal budget. Compare every
        order, fill and balance with Webull.

Passing all of this does not enable live trading. That needs Pearl's separate
approval and a code change.
