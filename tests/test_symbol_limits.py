import os
import unittest
from unittest import mock

import numpy as np
import pandas as pd

import config
from strategy.strategy_manager import StrategyManager
from tests.test_backtest import SimCase, make_data, quiet, signal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class LimitValueTest(unittest.TestCase):

    def test_gold_allows_one_position_and_the_others_keep_the_general_limit(self):
        self.assertEqual(config.max_positions_for("XAUUSD"), 1)
        for symbol in config.SYMBOLS:
            if symbol != "XAUUSD":
                self.assertEqual(config.max_positions_for(symbol), config.MAX_POSITIONS_PER_SYMBOL)

    def test_bot_strategies_and_backtest_use_the_same_rule(self):
        for path in ("main.py", "strategy/strategy_manager.py", "backtest/portfolio.py"):
            with open(os.path.join(ROOT, path), encoding="utf-8") as fh:
                source = fh.read()
            self.assertIn("config.max_positions_for(symbol)", source, path)
            self.assertNotIn("config.MAX_POSITIONS_PER_SYMBOL", source, path)


class SimulatedLimitTest(SimCase):

    def run_two_strategies(self, symbol):
        data = {symbol: make_data([quiet(), quiet()], symbol=symbol)}
        signals = {(symbol, 0): [signal(symbol=symbol, strategy=s) for s in ("trend_following", "breakout")]}
        return self.simulate(data, signals, balance=100_000.0)

    def test_second_gold_signal_is_discarded(self):
        result = self.run_two_strategies("XAUUSD")
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.rejections["max_positions_per_symbol"], 1)

    def test_other_symbols_still_allow_two(self):
        self.assertEqual(len(self.run_two_strategies("EURUSD").trades), 2)


class StrategyManagerLimitTest(unittest.TestCase):

    def strategies_consulted(self, symbol):
        """True se, con una posizione già aperta, le strategie vengono ancora interrogate."""
        manager = StrategyManager(mock.Mock(), mock.Mock(), [])
        strategy = mock.Mock(allowed_regimes=["ranging"])
        strategy.name = "breakout"
        strategy.check_entry_signal.return_value = None
        manager._strategies = {"breakout": strategy} if isinstance(manager._strategies, dict) else [strategy]
        regime = mock.Mock(adx=10.0, bbw=0.01, atr_ratio=1.0, confidence=1.0)
        regime.regime.value = "ranging"
        manager._regime_detector = mock.Mock(detect=mock.Mock(return_value=regime))
        df = pd.DataFrame({c: np.full(80, 1.1) for c in ("open", "high", "low", "close", "volume")})
        position = {"symbol": symbol, "strategy": "trend_following", "type": "BUY", "direction": "BUY"}
        manager.get_signals(symbol, df, df, 0.01, [position], 1)
        return strategy.check_entry_signal.called

    def test_open_gold_position_stops_new_signals_only_on_gold(self):
        self.assertFalse(self.strategies_consulted("XAUUSD"))
        self.assertTrue(self.strategies_consulted("EURUSD"))


if __name__ == "__main__":
    unittest.main()
