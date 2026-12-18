import unittest
from unittest.mock import patch

import dashboard as d


class DecisionPreviewTests(unittest.TestCase):
    def setUp(self):
        self.now = d.market_now()
        self.config = dict(strategy_mode="SURFER", symbol="SPY", contracts=1,
                           maximum_position_cost_dollars=30, max_entry_quote_age_seconds=5,
                           contract_selection_mode="closest_within_budget")
        self.scan = dict(key=d.preview_key(self.config), day=self.now.date(), at=self.now)
        self.chain = [
            dict(symbol=f"SPY{strike}{kind}", option_type=kind, strike=strike, ask=ask, bid=ask-.01,
                 bid_date=self.now.timestamp()-2, ask_date=self.now.timestamp()-1)
            for kind, strike, ask in [('call',500,1.10),('put',500,.80),('call',503,.25),
                                      ('call',502,.27),('put',498,.24)]]

    def collect(self):
        with patch.multiple(d, scanner_market_is_open=lambda:True,
                            get_market_quote=lambda symbol:dict(last=500),
                            get_expirations=lambda symbol:['2026-12-18']), \
                patch.object(d,'get_option_chain',return_value=self.chain) as chain:
            for side in ['CALL','PUT']:
                actual = d.select_atm_contract('SPY',side,preview=self.scan,config=self.config)
                self.assertEqual(actual['strike'],500)
            self.assertEqual(chain.call_count,2)

    def view(self, pending=None, budget=30, seconds=0, opened=True):
        with patch.object(d,'market_now',return_value=self.now+d.timedelta(seconds=seconds)), \
                patch.object(d,'broker_request',side_effect=AssertionError("preview must be offline")):
            return d.decision_preview(self.config,self.scan,pending or {},budget,'CALL',opened)

    def test_both_sides_use_closest_affordable_strike(self):
        self.collect()
        view = self.view(budget=25)
        self.assertEqual(view['CALL']['strike'],502)
        self.assertEqual(view['PUT']['strike'],498)
        self.assertFalse(view['CALL']['fits'])
        self.assertTrue(view['PUT']['fits'])
        self.assertEqual(view['CALL']['age'],2)
        self.assertTrue(view['CALL']['fresh'])
        self.assertFalse(self.view(seconds=4)['CALL']['fresh'])

    def test_locked_contract_overrides_estimate_even_if_quote_missing(self):
        self.collect()
        locked = dict(active=True,direction='PUT',option_symbol='LOCKEDPUT',
                      contract=dict(strike=495,expiration='2026-12-18'),preview_book=None)
        view = self.view(locked)
        self.assertEqual(view['preference'],'PUT')
        self.assertEqual(view['PUT']['symbol'],'LOCKEDPUT')
        self.assertIsNone(view['PUT']['cost'])
        locked['preview_book'] = dict(self.chain[-1],ask=.32)
        self.assertFalse(self.view(locked)['PUT']['fits'])

    def test_no_match_closed_and_changed_settings(self):
        self.config['contracts'] = 2
        self.scan['key'] = d.preview_key(self.config)
        self.collect()
        self.assertIsNone(self.view()['CALL'])
        self.assertNotIn('CALL',self.view(opened=False))
        self.config['symbol'] = 'NVDA'
        self.assertNotIn('PUT',self.view())

    def test_strict_atm_and_invalid_books(self):
        self.config['contract_selection_mode'] = 'strict_atm'
        self.scan['key'] = d.preview_key(self.config)
        self.collect()
        self.assertEqual(self.view()['CALL']['strike'],500)
        self.assertFalse(self.view()['CALL']['fits'])
        original = self.scan['CALL'].copy()
        for overrides in (dict(bid_date=None),dict(bid=2),dict(ask_date=self.now.timestamp()+2)):
            self.scan['CALL'] = dict(original, **overrides)
            self.assertIsNone(self.view()['CALL']['age'])
