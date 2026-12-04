import unittest
from types import SimpleNamespace
from unittest import mock

import MetaTrader5 as mt5
import numpy as np
import pandas as pd

import config
from risk.risk_manager import RiskManager
from risk.sizing import floor_volume, normalize_price, size_position
from signals.scoring import Direction

EURUSD = SimpleNamespace(
    volume_min=0.01, volume_max=100.0, volume_step=0.01,
    trade_tick_size=0.00001, digits=5, point=0.00001,
)
INDEX = SimpleNamespace(
    volume_min=0.10, volume_max=50.0, volume_step=0.10,
    trade_tick_size=0.01, digits=2, point=0.01,
)


def fake_profit(value_per_price_unit):
    """order_calc_profit lineare: valore per lotto e per unità di prezzo."""
    def calc(order_type, symbol, volume, price_open, price_close):
        sign = 1 if order_type == mt5.ORDER_TYPE_BUY else -1
        return sign * (price_close - price_open) * volume * value_per_price_unit
    return calc


class SizePositionTest(unittest.TestCase):

    def size(self, calc, entry, sl, budget, info=EURUSD, is_buy=True):
        with mock.patch("MetaTrader5.order_calc_profit", side_effect=calc):
            return size_position("X", is_buy, entry, sl, budget, info)

    def test_volume_rounds_down_never_up(self):
        # 0.0199 lotti teorici: l'arrotondamento al più vicino darebbe 0.02
        result = self.size(fake_profit(100_000), 1.1000, 1.0950, 9.95)
        self.assertEqual(result.volume, 0.01)
        self.assertAlmostEqual(result.risk_amount, 5.0)

    def test_min_lot_over_budget_is_rejected_not_forced(self):
        result = self.size(fake_profit(100_000), 1.1000, 1.0950, 1.0)
        self.assertFalse(result.approved)
        self.assertEqual(result.volume, 0.0)
        self.assertIn("min_lot_risk_5.00_over_budget_1.00", result.rejection_reason)

    def test_risk_never_exceeds_budget(self):
        for budget in (5.01, 7.3, 12.49, 100.0, 987.65):
            result = self.size(fake_profit(100_000), 1.1000, 1.0950, budget)
            self.assertTrue(result.approved)
            self.assertLessEqual(result.risk_amount, budget)

    def test_volume_is_multiple_of_coarse_step(self):
        result = self.size(fake_profit(1.0), 18000.0, 17900.0, 39.0, info=INDEX)
        self.assertEqual(result.volume, 0.3)

    def test_volume_capped_at_broker_max(self):
        result = self.size(fake_profit(100_000), 1.1000, 1.0950, 10_000_000.0)
        self.assertEqual(result.volume, 100.0)

    def test_nonlinear_calc_is_verified_on_final_volume(self):
        linear = fake_profit(100_000)

        def calc(order_type, symbol, volume, price_open, price_close):
            # Al lotto intero rientrerebbe nel budget, al volume reale no
            profit = linear(order_type, symbol, volume, price_open, price_close)
            return profit if volume == 1.0 else profit * 1.02

        result = self.size(calc, 1.1000, 1.0950, 50.0)
        self.assertLessEqual(result.risk_amount, 50.0)
        self.assertEqual(result.volume, 0.09)

    def test_unavailable_calc_is_rejected(self):
        result = self.size(lambda *a: None, 1.1000, 1.0950, 100.0)
        self.assertEqual(result.rejection_reason, "order_calc_profit_unavailable")

    def test_stop_on_wrong_side_is_rejected(self):
        long_ = self.size(fake_profit(100_000), 1.1000, 1.1050, 100.0)
        short = self.size(fake_profit(100_000), 1.1000, 1.0950, 100.0, is_buy=False)
        self.assertEqual(long_.rejection_reason, "invalid_stop_side")
        self.assertEqual(short.rejection_reason, "invalid_stop_side")

    def test_short_position(self):
        result = self.size(fake_profit(100_000), 1.1000, 1.1050, 50.01, is_buy=False)
        self.assertEqual(result.volume, 0.1)
        self.assertAlmostEqual(result.risk_amount, 50.0)

    def test_zero_budget_is_rejected(self):
        result = self.size(fake_profit(100_000), 1.1000, 1.0950, 0.0)
        self.assertEqual(result.rejection_reason, "risk_budget_zero")


class HelpersTest(unittest.TestCase):

    def test_floor_volume_survives_float_noise(self):
        self.assertEqual(floor_volume(0.3, 0.1), 0.3)
        self.assertEqual(floor_volume(0.29999, 0.1), 0.2)
        self.assertEqual(floor_volume(0.07, 0.01), 0.07)

    def test_normalize_price_uses_tick_size_not_digits(self):
        self.assertEqual(normalize_price(18000.13, 0.25, 2), 18000.25)
        self.assertEqual(normalize_price(1.234567, 0.00001, 5), 1.23457)


class ComputeTradeSetupTest(unittest.TestCase):

    def setUp(self):
        n = 60
        close = 1.1 + np.linspace(0, 0.01, n)
        self.df = pd.DataFrame({
            "open": close, "high": close + 0.001, "low": close - 0.001,
            "close": close, "volume": np.full(n, 100.0),
        })
        self.cfg = config.build_strategy_config(config.STRAT_TREND)

    def setup_trade(self, balance, confidence=100.0, equity=None):
        rm = RiskManager()
        rm.update_account(balance, equity=equity)
        with mock.patch("MetaTrader5.symbol_info", return_value=EURUSD), \
             mock.patch("MetaTrader5.account_info", return_value=SimpleNamespace(currency="EUR")), \
             mock.patch("MetaTrader5.order_calc_profit", side_effect=fake_profit(100_000)):
            return rm.compute_trade_setup(
                "EURUSD", Direction.LONG, self.df, confidence, 1.0, 0, self.cfg
            )

    def test_small_account_is_rejected(self):
        setup = self.setup_trade(100.0)
        self.assertFalse(setup.approved)
        self.assertIn("min_lot_risk", setup.rejection_reason)

    def test_large_account_reports_budget_and_effective_risk(self):
        setup = self.setup_trade(100_000.0)
        self.assertTrue(setup.approved)
        self.assertAlmostEqual(setup.risk_budget, 100_000 * 0.01 * 0.25)
        self.assertGreater(setup.risk_amount, 0.0)
        self.assertLessEqual(setup.risk_amount, setup.risk_budget)

    def test_floating_loss_reduces_budget(self):
        flat = self.setup_trade(100_000.0)
        floating = self.setup_trade(100_000.0, equity=99_000.0)
        self.assertLess(floating.risk_budget, flat.risk_budget)


class CheckExecutionTest(unittest.TestCase):

    def check(self, tick, volume=0.10, stop=1.0950, budget=50.0):
        with mock.patch("MetaTrader5.symbol_info", return_value=EURUSD), \
             mock.patch("MetaTrader5.symbol_info_tick", return_value=tick), \
             mock.patch("MetaTrader5.order_calc_profit", side_effect=fake_profit(100_000)):
            return RiskManager().check_execution("EURUSD", "buy", volume, stop, budget)

    def test_volume_reduced_when_price_moved_away_from_stop(self):
        result = self.check(SimpleNamespace(bid=1.1010, ask=1.1012))
        self.assertTrue(result.approved)
        self.assertEqual(result.volume, 0.08)
        self.assertEqual(result.price, 1.1012)
        self.assertLessEqual(result.risk_amount, 50.0)

    def test_volume_never_increased(self):
        result = self.check(SimpleNamespace(bid=1.0980, ask=1.0981))
        self.assertEqual(result.volume, 0.10)
        self.assertLess(result.risk_amount, 50.0)

    def test_price_through_stop_is_rejected(self):
        result = self.check(SimpleNamespace(bid=1.0940, ask=1.0941))
        self.assertEqual(result.rejection_reason, "invalid_stop_side")

    def test_missing_market_data_is_rejected(self):
        self.assertEqual(self.check(None).rejection_reason, "market_data_unavailable")
        self.assertEqual(
            self.check(SimpleNamespace(bid=0.0, ask=0.0)).rejection_reason,
            "market_data_unavailable",
        )

    def test_signal_without_budget_is_rejected(self):
        result = self.check(SimpleNamespace(bid=1.1, ask=1.1), budget=0.0)
        self.assertEqual(result.rejection_reason, "risk_budget_zero")


if __name__ == "__main__":
    unittest.main()
