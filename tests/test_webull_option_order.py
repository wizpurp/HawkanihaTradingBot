import unittest
from datetime import date
from webull_option_order import build_limit_option_order


class WebullOrderTests(unittest.TestCase):
    def order(self, **changes):
        params = dict(contract="SPY270104C00723000", intent="BUY_TO_OPEN", quantity=1,
                      limit_price="0.29", client_order_id="entry123",
                      max_cost="30", estimated_fees="0.10", today=date(2027, 1, 4))
        params.update(changes)
        return build_limit_option_order(**params)

    def test_entry(self):
        order = self.order()
        self.assertEqual(order["order_type"], "LIMIT")
        self.assertEqual(order["position_intent"], "BUY_TO_OPEN")
        self.assertEqual(order["limit_price"], "0.29")
        # Webull requires these on the order as well as on the leg.
        self.assertEqual((order["instrument_type"], order["market"], order["symbol"]), ("OPTION", "US", "SPY"))
        self.assertEqual(order["legs"][0], {
            "side": "BUY", "quantity": "1", "symbol": "SPY",
            "strike_price": "723", "option_expire_date": "2027-01-04",
            "instrument_type": "OPTION", "option_type": "CALL", "market": "US"})

    def test_put_exit(self):
        order = self.order(contract="SPY270104P00712500", intent="SELL_TO_CLOSE",
                           max_cost=None, estimated_fees=None, client_order_id="exit123")
        self.assertEqual(order["side"], "SELL")
        self.assertEqual(order["position_intent"], "SELL_TO_CLOSE")
        self.assertEqual(order["legs"][0]["option_type"], "PUT")
        self.assertEqual(order["legs"][0]["strike_price"], "712.5")

    def test_cost_guard(self):
        for changes in ({"limit_price": ".31"}, {"limit_price": ".30"},
                        {"quantity": 2}, {"estimated_fees": None}, {"max_cost": None},
                        {"max_cost": "NaN"}, {"estimated_fees": "-1"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.order(**changes)

    def test_invalid_input(self):
        for changes in ({"contract": "SPY"}, {"contract": "SPY270230C00723000"},
                        {"contract": "SPY1270104C00723000"}, {"quantity": True},
                        {"quantity": 0}, {"client_order_id": "x"*33},
                        {"intent": "SELL_TO_OPEN"}, {"limit_price": ".001"},
                        {"limit_price": "NaN"}, {"limit_price": "Infinity"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.order(**changes)

    def test_expired_contract_refused(self):
        self.order(today=date(2027, 1, 4))  # Same-day expiry is allowed.
        with self.assertRaisesRegex(ValueError, "expired"):
            self.order(today=date(2027, 1, 5))
        with self.assertRaisesRegex(ValueError, "expired"):
            self.order(contract="SPY200103C00300000", today=None)

    def test_malformed_contract_types(self):
        for contract in (None, 12345, "SPY\u0662\u06670104C00723000"):
            with self.subTest(contract=contract), self.assertRaises(ValueError):
                self.order(contract=contract)

    def test_stable_order_identity(self):
        self.assertEqual(self.order(), self.order())


if __name__ == "__main__":
    unittest.main()
