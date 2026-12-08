from types import SimpleNamespace
import unittest
from unittest import mock

import config
from risk.risk_engine import AccountState, RiskEngine
from tests.test_sizing import ComputeTradeSetupTest

BLOCKS = (config.STRAT_TREND, config.STRAT_PULLBACK, config.STRAT_MEAN_REV, config.STRAT_BREAKOUT)


def engine(block, threshold=None):
    cfg = config.build_strategy_config(block)
    if threshold is not None:
        cfg["risk"]["kelly_min_capital"] = threshold
    return RiskEngine(cfg)


class KellyThresholdTest(unittest.TestCase):

    def test_threshold_lives_in_config(self):
        self.assertEqual(config.KELLY_MIN_CAPITAL, 1000.0)
        self.assertEqual(config.build_strategy_config(config.STRAT_TREND)["risk"]["kelly_min_capital"], 1000.0)

    def test_requested_capitals_on_every_strategy(self):
        cases = ((100.0, False), (500.0, False), (999.99, False), (1000.0, True), (1000.01, True), (4907.41, True))
        for block in BLOCKS:
            e = engine(block)
            for capital, kelly_on in cases:
                with self.subTest(strategy=block["name"], capital=capital):
                    expected = capital * 0.01 * (block["kelly_fraction"] if kelly_on else 1.0)
                    self.assertAlmostEqual(e._risk_budget(capital, 100.0), expected)

    def test_strategy_fractions_are_unchanged(self):
        self.assertEqual([b["kelly_fraction"] for b in BLOCKS], [0.25, 0.25, 0.20, 0.20])
        for block in BLOCKS:
            self.assertEqual(engine(block).kelly_fraction, block["kelly_fraction"])

    def test_confidence_still_scales_the_budget_below_the_threshold(self):
        e = engine(config.STRAT_TREND)
        self.assertAlmostEqual(e._risk_budget(100.0, 55.0), 100.0 * 0.01 * 0.6)
        self.assertAlmostEqual(e._risk_budget(100.0, 100.0), 100.0 * 0.01 * 1.0)

    def test_risk_percentage_is_not_raised(self):
        e = engine(config.STRAT_TREND)
        for capital in (100.0, 999.99, 1000.0, 50_000.0):
            self.assertLessEqual(e._risk_budget(capital, 100.0), capital * config.RISK_PER_TRADE_PCT / 100)

    def test_threshold_can_be_changed_without_touching_code(self):
        e = engine(config.STRAT_TREND, threshold=2500.0)
        self.assertAlmostEqual(e._risk_budget(2000.0, 100.0), 20.0)
        self.assertAlmostEqual(e._risk_budget(2500.0, 100.0), 2500.0 * 0.01 * 0.25)

    def test_without_the_key_kelly_always_applies_as_before(self):
        cfg = config.build_strategy_config(config.STRAT_TREND)
        del cfg["risk"]["kelly_min_capital"]
        self.assertAlmostEqual(RiskEngine(cfg)._risk_budget(100.0, 100.0), 100.0 * 0.01 * 0.25)

    def test_threshold_uses_the_same_capital_as_the_budget(self):
        # risk_capital è il minimo tra balance ed equity: una perdita aperta sotto la soglia toglie Kelly
        from datetime import date
        account = AccountState(balance=1200.0, peak_equity=1200.0, daily_start_equity=1200.0,
                               daily_date=date.today(), equity=950.0)
        self.assertEqual(account.risk_capital, 950.0)
        e = engine(config.STRAT_TREND)
        self.assertEqual(e.kelly_factor(account.risk_capital), 1.0)
        self.assertEqual(e.kelly_factor(account.balance), 0.25)


class SmallAccountSetupTest(unittest.TestCase):

    def setUp(self):
        self.helper = ComputeTradeSetupTest()
        self.helper.setUp()
        self.setup_trade = self.helper.setup_trade

    def test_floating_loss_below_the_threshold_removes_kelly_in_the_real_path(self):
        # Balance 1.200 € ma equity 950 €: il capitale di rischio è 950, quindi niente Kelly
        setup = self.setup_trade(1200.0, equity=950.0)
        self.assertTrue(setup.approved)
        self.assertAlmostEqual(setup.risk_budget, 9.50)
        flat = self.setup_trade(1200.0)
        self.assertFalse(flat.approved)
        self.assertEqual(flat.rejection_reason, "min_lot_risk_4.00_over_budget_3.00")

    def test_small_account_budget_has_no_kelly_but_min_lot_is_still_not_forced(self):
        # Lotto minimo: 4,00 € allo stop. Budget senza Kelly: 1,00 €. Il trade resta scartato.
        setup = self.setup_trade(100.0)
        self.assertFalse(setup.approved)
        self.assertEqual(setup.rejection_reason, "min_lot_risk_4.00_over_budget_1.00")

    def test_budget_on_both_sides_of_the_threshold(self):
        below = self.setup_trade(999.99)
        self.assertTrue(below.approved)
        self.assertAlmostEqual(below.risk_budget, 999.99 * 0.01)
        self.assertLessEqual(below.risk_amount, below.risk_budget)
        # A 1.000 € torna Kelly: budget 2,50 €, sotto il lotto minimo, quindi niente trade
        at = self.setup_trade(1000.0)
        self.assertFalse(at.approved)
        self.assertEqual(at.rejection_reason, "min_lot_risk_4.00_over_budget_2.50")


if __name__ == "__main__":
    unittest.main()
