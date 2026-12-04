import time
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd

import config
from backtest.portfolio import SymbolData
from data import market_data as md
from data.market_data import MarketData

OFFSET = 7200


def tick(bid=1.1000, ask=1.1002, age=1):
    return SimpleNamespace(bid=bid, ask=ask, time=time.time() + OFFSET - age)


class SpreadTest(unittest.TestCase):

    def spread(self, value, offset=OFFSET, method="get_spread_pct"):
        info = SimpleNamespace(point=0.00001)
        with mock.patch("MetaTrader5.symbol_info_tick", return_value=value), \
             mock.patch("MetaTrader5.symbol_info", return_value=info), \
             mock.patch("MetaTrader5.last_error", return_value=(0, "")), \
             mock.patch.object(md, "estimate_server_offset", return_value=offset):
            return getattr(MarketData(), method)("EURUSD")

    def test_normal_tick_gives_the_spread(self):
        self.assertAlmostEqual(self.spread(tick()), 0.0002 / 1.1002 * 100, places=4)

    def test_real_zero_spread_stays_zero(self):
        self.assertEqual(self.spread(tick(bid=1.1, ask=1.1)), 0.0)

    def test_missing_tick_is_not_a_zero_spread(self):
        self.assertIsNone(self.spread(None))

    def test_invalid_prices_are_refused(self):
        self.assertIsNone(self.spread(tick(bid=0.0)))
        self.assertIsNone(self.spread(tick(ask=0.0)))
        self.assertIsNone(self.spread(tick(bid=1.2, ask=1.1)))

    def test_old_tick_is_refused(self):
        self.assertIsNone(self.spread(tick(age=config.MAX_TICK_AGE_SECONDS + 5)))
        self.assertIsNotNone(self.spread(tick(age=config.MAX_TICK_AGE_SECONDS - 5)))

    def test_unknown_freshness_is_refused(self):
        self.assertIsNone(self.spread(tick(), offset=None))

    def test_spread_points_follow_the_same_rules(self):
        self.assertAlmostEqual(self.spread(tick(), method="get_spread_points"), 20.0, places=4)
        self.assertIsNone(self.spread(None, method="get_spread_points"))


def bars(count=300):
    """Barre H1 con escursione variabile; l'ultima è quella in formazione."""
    rng   = np.random.default_rng(7)
    close = 1.10 + np.cumsum(rng.normal(0, 0.0005, count))
    span  = rng.uniform(0.0005, 0.0020, count)
    return pd.DataFrame({
        "timestamp": pd.date_range("2026-01-05", periods=count, freq="h"),
        "open":      close,
        "high":      close + span,
        "low":       close - span,
        "close":     close,
        "volume":    100.0,
    })


class ClosedBarIndicatorsTest(unittest.TestCase):

    def indicators(self, frame):
        with mock.patch.object(MarketData, "get_ohlcv_ltf", return_value=frame):
            return MarketData().get_indicators("EURUSD")

    def test_forming_bar_does_not_move_the_atr(self):
        calm  = bars()
        spike = calm.copy()
        spike.loc[spike.index[-1], "high"] += 0.05
        self.assertEqual(self.indicators(calm)["atr"], self.indicators(spike)["atr"])

    def test_all_indicators_stop_at_the_last_closed_bar(self):
        frame  = bars()
        result = self.indicators(frame)
        self.assertEqual(result["close"], frame["close"].iloc[-2])
        self.assertEqual(result["df"]["timestamp"].iloc[-1], frame["timestamp"].iloc[-2])

    def test_same_atr_as_the_backtest(self):
        # Il backtest, alla barra i, usa l'ATR calcolato fino a i-1
        frame    = bars()
        expected = SymbolData._atr(frame)[-2]
        self.assertAlmostEqual(self.indicators(frame)["atr"], float(expected), places=12)

    def test_too_few_closed_bars_give_nothing(self):
        needed = config.STRAT_TREND["ema_slow"] + 10
        self.assertIsNone(self.indicators(bars(needed)))
        self.assertIsNotNone(self.indicators(bars(needed + 1)))

    def test_no_data_gives_nothing(self):
        self.assertIsNone(self.indicators(None))
