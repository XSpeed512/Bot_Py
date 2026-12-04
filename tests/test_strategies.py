from datetime import datetime, timezone
import unittest
from types import SimpleNamespace
from unittest import mock

import MetaTrader5 as mt5
import numpy as np
import pandas as pd

import config
from backtest.historical_runner import HistoricalRunner
from risk.risk_engine import AccountState, RiskEngine
from risk.risk_manager import RiskManager, TradeSetup
from signals.filters import EntryFilterEngine
from signals.scoring import Direction, ScoringEngine
from strategy.base_strategy import BaseStrategy
from strategy.breakout import BreakoutStrategy
from strategy.mean_reversion import MeanReversionStrategy
from strategy.regime import Regime, RegimeDetector
from strategy.sessions import in_session, session_allowed

LONDON_HOURS = datetime(2026, 1, 15, 10, tzinfo=timezone.utc)
INFO = SimpleNamespace(
    volume_min=0.01, volume_max=100.0, volume_step=0.01,
    trade_tick_size=0.01, digits=2, point=0.01,
)


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def fake_profit(order_type, symbol, volume, price_open, price_close):
    sign = 1 if order_type == mt5.ORDER_TYPE_BUY else -1
    return sign * (price_close - price_open) * volume * 100


def frame(closes, spread=0.5, volumes=None, lows=None):
    closes = np.asarray(closes, dtype=float)
    return pd.DataFrame({
        "timestamp": pd.date_range("2026-01-01", periods=len(closes), freq="h"),
        "open":   closes,
        "high":   closes + spread,
        "low":    closes - spread if lows is None else lows,
        "close":  closes,
        "volume": 100 if volumes is None else volumes,
    })


class SessionTest(unittest.TestCase):

    def test_london_follows_british_summer_time(self):
        self.assertTrue(in_session(utc(2026, 7, 15, 7), "london"))
        self.assertFalse(in_session(utc(2026, 1, 15, 7), "london"))
        self.assertTrue(in_session(utc(2026, 1, 15, 16), "london"))
        self.assertFalse(in_session(utc(2026, 7, 15, 16), "london"))

    def test_new_york_follows_us_daylight_saving(self):
        self.assertTrue(in_session(utc(2026, 7, 15, 12), "new_york"))
        self.assertFalse(in_session(utc(2026, 1, 15, 12), "new_york"))

    def test_europe_and_us_change_hour_on_different_dates(self):
        # 2026-10-28: Londra già all'ora solare, New York ancora all'ora legale
        moment = utc(2026, 10, 28, 12)
        self.assertTrue(in_session(moment, "new_york"))
        self.assertFalse(in_session(utc(2026, 11, 4, 12), "new_york"))

    def test_tokyo_has_no_daylight_saving(self):
        for month in (1, 7):
            self.assertTrue(in_session(utc(2026, month, 15, 23), "asian"))
            self.assertFalse(in_session(utc(2026, month, 15, 8), "asian"))

    def test_empty_list_does_not_filter_and_unknown_session_is_closed(self):
        self.assertTrue(session_allowed(utc(2026, 1, 15, 3), []))
        self.assertFalse(session_allowed(utc(2026, 1, 15, 10), ["mars"]))

    def test_strategy_and_entry_filter_share_the_same_rule(self):
        engine = EntryFilterEngine(config.build_strategy_config(config.STRAT_TREND))
        for moment in (utc(2026, 7, 15, 7), utc(2026, 1, 15, 7), utc(2026, 7, 15, 21), utc(2026, 1, 15, 21)):
            self.assertEqual(
                engine._session_filter(moment),
                BaseStrategy._session_ok(moment, config.STRAT_TREND["session_filter"]),
            )


class RegimeTest(unittest.TestCase):

    def setUp(self):
        self.detector = RegimeDetector(config.build_strategy_config(config.STRAT_TREND))

    def classify(self, adx=30.0, trend_dir=1, bbw_ratio=1.2):
        return self.detector._classify(adx, 0.01, 1.0, trend_dir, bbw_ratio).regime

    def test_trend_needs_bands_wider_than_own_median_not_an_absolute_width(self):
        self.assertEqual(self.classify(), Regime.TRENDING_BULL)
        self.assertEqual(self.classify(trend_dir=-1), Regime.TRENDING_BEAR)
        self.assertEqual(self.classify(bbw_ratio=0.8), Regime.RANGING)

    def test_low_adx_is_ranging(self):
        self.assertEqual(self.classify(adx=15.0), Regime.RANGING)

    def test_no_direction_is_not_called_a_bull_trend(self):
        self.assertEqual(self.classify(trend_dir=0), Regime.RANGING)

    def test_band_ratio_does_not_depend_on_the_price_scale(self):
        rng = np.random.default_rng(1)
        closes = 100 + np.cumsum(rng.normal(0, 0.3, 200))
        low = self.detector._bbw_ratio(frame(closes))
        high = self.detector._bbw_ratio(frame(closes * 1000))
        self.assertAlmostEqual(low, high, places=6)

    def test_same_chart_gets_same_regime_at_any_price_scale(self):
        rng = np.random.default_rng(2)
        moves = np.concatenate([rng.normal(0, 0.1, 150), rng.normal(0.25, 0.1, 50)])
        closes = 100 * np.exp(np.cumsum(moves) / 100)
        forex = self.detector.detect(frame(closes / 100, spread=0.001))
        index = self.detector.detect(frame(closes * 300, spread=3.0))
        self.assertEqual(forex.regime, index.regime)


class TrendScoreTest(unittest.TestCase):

    def test_stacked_averages_reach_full_alignment(self):
        scorer = ScoringEngine(config.build_strategy_config(config.STRAT_TREND))
        rising = frame(np.linspace(100, 200, 280))
        falling = frame(np.linspace(200, 100, 280))
        # Senza l'allineamento il punteggio non può superare 0.6
        self.assertGreater(scorer._trend_score(rising, Direction.LONG), 0.9)
        self.assertGreater(scorer._trend_score(falling, Direction.SHORT), 0.9)

    def test_wrong_side_scores_low(self):
        scorer = ScoringEngine(config.build_strategy_config(config.STRAT_TREND))
        rising = frame(np.linspace(100, 200, 280))
        self.assertLess(scorer._trend_score(rising, Direction.SHORT), 0.5)


class RiskEngineTest(unittest.TestCase):

    def compute(self, block=None, target=None, df=None):
        engine = RiskEngine(config.build_strategy_config(block or config.STRAT_TREND))
        account = AccountState(
            balance=10_000.0, peak_equity=10_000.0, daily_start_equity=10_000.0,
            daily_date=LONDON_HOURS.date(),
        )
        df = df if df is not None else frame([100.0] * 60)
        return engine.compute(df, Direction.LONG, 80.0, account, 1.0, target_price=target)

    def with_deep_swing(self):
        lows = np.full(60, 99.5)
        lows[-3] = 92.0
        return frame([100.0] * 60, lows=lows)

    def test_ratio_is_measured_on_the_strategy_target(self):
        result = self.compute(target=110.0)
        self.assertEqual(result.take_profit, 110.0)
        self.assertAlmostEqual(result.r_r_ratio, (110 - 100) / (100 - result.stop_loss), places=2)

    def test_close_target_is_rejected_by_the_unchanged_minimum(self):
        result = self.compute(target=100.5)
        self.assertFalse(result.approved)
        self.assertTrue(result.rejection_reason.startswith("poor_rr"))

    def test_target_on_the_wrong_side_is_rejected(self):
        result = self.compute(target=99.0)
        self.assertFalse(result.approved)
        self.assertEqual(result.rejection_reason, "target_not_beyond_entry")

    def test_default_stop_extends_to_the_recent_swing(self):
        result = self.compute(df=self.with_deep_swing())
        self.assertLess(result.stop_loss, 92.0)

    def test_breakout_stop_stays_at_the_atr_distance(self):
        result = self.compute(block=config.STRAT_BREAKOUT, df=self.with_deep_swing())
        self.assertTrue(result.approved)
        self.assertAlmostEqual(result.r_r_ratio, 4.0 / 1.5, places=2)
        self.assertGreater(result.stop_loss, 92.0)

    def test_only_breakout_skips_the_swing(self):
        for block in config.get_all_strategies():
            cfg = config.build_strategy_config(block)
            self.assertEqual(cfg["risk"]["sl_use_swing"], block["name"] != "breakout", block["name"])


class MeanReversionTest(unittest.TestCase):
    """Indicatori fissati: si verifica il percorso fino al trade, col rischio reale."""

    def setUp(self):
        for name, fake in (("order_calc_profit", fake_profit),):
            patcher = mock.patch(f"MetaTrader5.{name}", side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, value in (("symbol_info", INFO), ("account_info", SimpleNamespace(currency="EUR"))):
            patcher = mock.patch(f"MetaTrader5.{name}", return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.risk = RiskManager()
        self.risk.update_account(100_000.0)
        tracker = mock.Mock()
        tracker.setup_confidence_multiplier.return_value = 1.0
        cfg = config.build_strategy_config(config.STRAT_MEAN_REV)
        self.strategy = MeanReversionStrategy(cfg, self.risk, tracker)

    def signal(self, ema, rsi=15.0, adx=8.0, df=None):
        if df is None:
            df = self.oversold_frame()
        with mock.patch.object(BaseStrategy, "_rsi", return_value=rsi), \
             mock.patch.object(BaseStrategy, "_adx", return_value=adx), \
             mock.patch.object(BaseStrategy, "_atr", return_value=1.0), \
             mock.patch.object(BaseStrategy, "_ema", return_value=ema), \
             mock.patch.object(BaseStrategy, "_bbands", return_value=(103.0, 100.0, 97.0)):
            return self.strategy.check_entry_signal(
                "XAUUSD", df, df, "ranging", 0, LONDON_HOURS, 0.001
            )

    @staticmethod
    def oversold_frame(lows=None):
        df = frame([97.0] * 120, lows=lows)
        df.loc[df.index[-1], ["open", "high", "low", "close"]] = [96.0, 97.0, 95.9, 96.5]
        return df

    def test_strategy_can_generate_an_approved_trade(self):
        signal = self.signal(ema=100.0)
        self.assertIsNotNone(signal)
        self.assertEqual(signal.direction, "buy")
        self.assertGreater(signal.volume, 0)

    def test_take_profit_is_the_central_average(self):
        signal = self.signal(ema=100.0)
        self.assertEqual(signal.take_profit, 100.0)

    def test_ratio_is_the_one_on_the_real_target(self):
        signal = self.signal(ema=100.0)
        expected = (100.0 - signal.entry_price) / (signal.entry_price - signal.stop_loss)
        self.assertAlmostEqual(signal.r_r_ratio, expected, places=2)
        self.assertGreaterEqual(signal.r_r_ratio, 1.5)

    def test_target_too_close_for_a_wide_stop_stays_rejected(self):
        lows = np.full(120, 96.5)
        lows[-3] = 92.0
        self.assertIsNone(self.signal(ema=100.0, df=self.oversold_frame(lows)))

    def test_confidence_threshold_is_reachable_but_still_filters(self):
        c = self.strategy._compute_confidence
        best = c(10.0, 5.0, 5.0, 1.0, 0.9, 200, 100, True)
        worst = c(29.9, 24.9, 2.5, 1.0, 0.1, 80, 100, True)
        threshold = config.STRAT_MEAN_REV["min_confidence"]
        self.assertGreaterEqual(best, threshold)
        self.assertLess(worst, threshold)
        self.assertLessEqual(best, 100)


class BreakoutTest(unittest.TestCase):

    def run_strategy(self, df, spread=0.001):
        risk = mock.Mock()
        risk.compute_trade_setup.return_value = TradeSetup(
            symbol="X", direction="buy", volume=0.1, entry_price=1.0, stop_loss=0.9,
            take_profit=1.2, atr=0.1, risk_amount=1.0, r_r_ratio=2.0, approved=True,
        )
        tracker = mock.Mock()
        tracker.setup_confidence_multiplier.return_value = 1.0
        cfg = config.build_strategy_config(config.STRAT_BREAKOUT)
        strategy = BreakoutStrategy(cfg, risk, tracker)
        return strategy.check_entry_signal("X", df, df, "ranging", 0, LONDON_HOURS, spread)

    @staticmethod
    def chart(first_swing, last_swing, scale=1.0):
        rows = []
        for i in range(90):
            rows.append(100 + first_swing * (1 if i % 2 else -1))
        for i in range(29):
            rows.append(100 + last_swing * (1 if i % 2 else -1))
        closes = np.array(rows)
        spread = np.full(len(rows) + 1, 0.3)
        volumes = np.full(len(rows) + 1, 100.0)
        volumes[-1] = 300.0
        breakout = closes.max() + 6.0
        closes = np.append(closes, breakout)
        df = pd.DataFrame({
            "timestamp": pd.date_range("2026-01-01", periods=len(closes), freq="h"),
            "open": closes, "high": closes + spread, "low": closes - spread,
            "close": closes, "volume": volumes,
        })
        df.loc[df.index[-1], ["open", "high", "low"]] = [breakout - 5.5, breakout + 0.2, breakout - 5.6]
        for column in ("open", "high", "low", "close"):
            df[column] *= scale
        return df

    def test_break_after_compression_gives_a_signal(self):
        self.assertIsNotNone(self.run_strategy(self.chart(3.0, 0.3)))

    def test_break_without_compression_does_not(self):
        self.assertIsNone(self.run_strategy(self.chart(0.3, 3.0)))

    def test_compression_does_not_depend_on_the_price_scale(self):
        for scale in (0.01, 1.0, 300.0):
            self.assertIsNotNone(self.run_strategy(self.chart(3.0, 0.3, scale)), scale)
            self.assertIsNone(self.run_strategy(self.chart(0.3, 3.0, scale)), scale)


class ConfigurationTest(unittest.TestCase):

    def test_thresholds_stay_inside_tuning_bounds(self):
        lo, hi = config.SELF_IMPROVE_BOUNDS["min_confidence"]
        for block in config.get_all_strategies():
            self.assertTrue(lo <= block["min_confidence"] <= hi, block["name"])

    def test_required_ratio_was_not_lowered(self):
        engine = RiskEngine(config.build_strategy_config(config.STRAT_TREND))
        account = AccountState(
            balance=10_000.0, peak_equity=10_000.0, daily_start_equity=10_000.0,
            daily_date=LONDON_HOURS.date(),
        )
        df = frame([100.0] * 60)
        atr = engine._atr(df)
        below = 100.0 + 1.49 * (2.0 * atr)
        result = engine.compute(df, Direction.LONG, 80.0, account, 1.0, target_price=below)
        self.assertFalse(result.approved)


class ReportTest(unittest.TestCase):

    def trade(self, strategy, symbol, pnl, r):
        return SimpleNamespace(
            strategy_name=strategy, symbol=symbol, pnl=pnl, r_multiple=r, gross_pnl=pnl,
            spread_cost=1.0, slippage_cost=1.0, swap=0.0, commission=0.0, risk_amount=10.0,
        )

    def test_groups_can_be_crossed(self):
        trades = [self.trade("a", "X", 10.0, 1.0), self.trade("a", "Y", -5.0, -0.5), self.trade("b", "X", 2.0, 0.2)]
        report = HistoricalRunner._grouped(trades, ("strategy_name", "symbol"), 1000.0)
        self.assertEqual(sorted(report), ["a | X", "a | Y", "b | X"])

    def test_result_before_costs_puts_spread_and_slippage_back(self):
        report = HistoricalRunner._grouped([self.trade("a", "X", 10.0, 1.0)], "strategy_name", 1000.0)
        self.assertAlmostEqual(report["a"]["r_before_costs"], (10.0 + 2.0) / 10.0)
