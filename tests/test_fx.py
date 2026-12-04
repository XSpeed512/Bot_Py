import unittest
from types import SimpleNamespace
from unittest import mock

import MetaTrader5 as mt5
import numpy as np
import pandas as pd

import config
from backtest import historical_runner
from backtest.fx import HistoricalFx
from backtest.portfolio import PortfolioSimulator
from tests.test_backtest import (
    BASE, HOUR, INFO, M1_DTYPE, SPREAD_POINTS, ScriptedManager, SimCase, bar_time, make_data, quiet,
    signal, utc_key,
)

USD_INFO = SimpleNamespace(
    **vars(INFO), trade_contract_size=100_000, currency_profit="USD", currency_base="GBP"
)


def fx(rate=1.25, start=0):
    return HistoricalFx("EUR", {"USD": (np.array([start]), np.array([rate]))})


class RateTest(unittest.TestCase):

    def test_uses_the_last_bar_already_open(self):
        converter = HistoricalFx("EUR", {"USD": (np.array([100, 200, 300]), np.array([1.1, 1.2, 1.3]))})
        self.assertEqual(converter.rate("USD", 100), 1.1)
        self.assertEqual(converter.rate("USD", 299), 1.2)
        self.assertEqual(converter.rate("USD", 300), 1.3)
        self.assertEqual(converter.rate("USD", 999), 1.3)

    def test_account_currency_needs_no_rate(self):
        self.assertEqual(fx().rate("EUR", 100), 1.0)

    def test_time_before_the_history_is_an_error(self):
        with self.assertRaises(RuntimeError):
            fx(start=100).rate("USD", 99)

    def test_unknown_currency_is_an_error(self):
        with self.assertRaises(RuntimeError):
            fx().rate("JPY", 100)


class ProfitTest(unittest.TestCase):

    def profit(self, order_type, base="GBP", currency="USD", close=1.1100):
        info = SimpleNamespace(trade_contract_size=100_000, currency_profit=currency, currency_base=base)
        return fx(rate=1.25).profit(info, order_type, 1.0, 1.1000, close, 100)

    def test_converts_at_the_historical_rate(self):
        self.assertAlmostEqual(self.profit(mt5.ORDER_TYPE_BUY), 800.0, places=2)

    def test_sell_has_the_opposite_sign(self):
        self.assertAlmostEqual(self.profit(mt5.ORDER_TYPE_SELL), -800.0, places=2)

    def test_base_currency_of_the_account_converts_at_the_close_price(self):
        self.assertAlmostEqual(self.profit(mt5.ORDER_TYPE_BUY, base="EUR"), round(1000 / 1.11, 2), places=2)

    def test_profit_in_account_currency_is_not_converted(self):
        self.assertAlmostEqual(self.profit(mt5.ORDER_TYPE_BUY, currency="EUR"), 1000.0, places=2)


class SimulationWithFxTest(SimCase):

    def run_at(self, rate, budget=50.0, volume=1.0):
        ScriptedManager.script = {
            ("GBPUSD", utc_key(0)): [signal(symbol="GBPUSD", budget=budget, volume=volume)]
        }
        data = make_data(
            [quiet(), (1.1000, 1.1110, 1.0999, 1.1105)], symbol="GBPUSD", info=USD_INFO, spread=SPREAD_POINTS
        )
        with mock.patch.dict(config.BT_SPREAD_ADD_POINTS, {"GBPUSD": 0}):
            sim = PortfolioSimulator(
                {"GBPUSD": data}, 10_000.0,
                strategy_manager_factory=ScriptedManager,
                slippage_spread_mult=0.5,
                fx=fx(rate=rate),
            )
            return sim.run(start_time=bar_time(0))

    def test_broker_conversion_is_never_called(self):
        mt5.order_calc_profit.side_effect = AssertionError("cambio di oggi usato nel backtest")
        self.assertEqual(len(self.run_at(1.25).trades), 1)

    def test_amounts_and_size_follow_the_rate_of_the_time(self):
        # Stesso budget: con EUR più forte ogni lotto rischia meno euro e il volume sale
        strong, weak = self.run_at(1.50).trades[0], self.run_at(1.00).trades[0]
        self.assertGreater(strong.volume, weak.volume)
        self.assertLessEqual(max(strong.risk_amount, weak.risk_amount), 50.0 * (1 + config.FILL_RISK_TOLERANCE_PCT / 100))

    def test_same_inputs_give_the_same_trades(self):
        first, second = self.run_at(1.25), self.run_at(1.25)
        self.assertEqual(first.trades, second.trades)
        self.assertEqual(first.final_balance, second.final_balance)


class SpreadCorrectionTest(SimCase):

    def test_added_to_the_historical_spread(self):
        with mock.patch.dict(config.BT_SPREAD_ADD_POINTS, {"EURUSD": 5}):
            data = make_data([quiet()])
        self.assertAlmostEqual(data.spread[0], (SPREAD_POINTS + 5) * INFO.point)

    def test_missing_bars_are_filled_before_adding(self):
        with mock.patch.dict(config.BT_SPREAD_ADD_POINTS, {"EURUSD": 5}):
            data = make_data([quiet()])
        frame = pd.DataFrame({"spread": [10, 0, 0], "close": [1.0, 1.0, 1.0]})
        self.assertTrue(np.allclose(data._resolve_spread(frame, INFO.point, 0.02, 5), 15 * INFO.point))

    def test_no_correction_for_a_symbol_not_listed(self):
        with mock.patch.dict(config.BT_SPREAD_ADD_POINTS, {}, clear=True):
            data = make_data([quiet()])
        self.assertAlmostEqual(data.spread[0], SPREAD_POINTS * INFO.point)

    def test_percent_fallback_is_not_corrected(self):
        frame = pd.DataFrame({"spread": [0, 0], "close": [100.0, 100.0]})
        result = make_data([quiet()])._resolve_spread(frame, INFO.point, 0.02, 5)
        self.assertTrue(np.allclose(result, 0.02))

    def m1_path(self, m1_spread):
        with mock.patch.dict(config.BT_SPREAD_ADD_POINTS, {"EURUSD": 5}):
            data = make_data([quiet()])
        i = len(data.times) - 1
        rates = np.array(
            [(int(data.times[i]), BASE, BASE + 0.001, BASE - 0.001, BASE, m1_spread)], dtype=M1_DTYPE
        )
        sim = PortfolioSimulator({"EURUSD": data}, 10_000.0, m1_fetcher=lambda s, t: rates)
        sim._result = SimpleNamespace(m1_resolved=0, m1_missing=0)
        with mock.patch.object(sim, "_bar_is_decisive", return_value=True):
            return sim._intrabar_path(SimpleNamespace(symbol="EURUSD"), data, i)

    def test_m1_spread_gets_the_correction(self):
        self.assertAlmostEqual(self.m1_path(7)[0][5], 12 * INFO.point)

    def test_m1_without_spread_stays_missing(self):
        self.assertEqual(self.m1_path(0)[0][5], 0.0)


class FormulaCheckTest(unittest.TestCase):

    def check(self, broker):
        info = SimpleNamespace(
            trade_contract_size=100_000, currency_profit="USD", currency_base="GBP", trade_tick_size=0.00001
        )
        item = SimpleNamespace(sym_info=info, close=np.array([1.1]), times=np.array([100]))
        with mock.patch("MetaTrader5.order_calc_profit", return_value=broker), \
             mock.patch("MetaTrader5.last_error", return_value=(0, "")):
            historical_runner.HistoricalRunner._check_profit_formula({"GBPUSD": item}, fx(rate=1.25))

    def test_matching_amount_passes(self):
        self.check(800.0)

    def test_different_amount_stops_the_backtest(self):
        with self.assertRaises(RuntimeError):
            self.check(1000.0)

    def test_unavailable_broker_value_stops_the_backtest(self):
        with self.assertRaises(RuntimeError):
            self.check(None)
