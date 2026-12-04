import copy
from datetime import datetime, timedelta, timezone
import os
import unittest
from types import SimpleNamespace
from unittest import mock

import MetaTrader5 as mt5
import numpy as np
import pandas as pd

import config
from backtest import historical_runner
from backtest.engine import (
    WalkForward,
    apply_params,
    build_windows,
    compute_metrics,
    expand_grid,
    monte_carlo,
)
from backtest.portfolio import (
    HTF_WINDOW,
    LTF_WINDOW,
    PortfolioSimulator,
    SymbolData,
    _reason_key,
    server_to_utc,
)
from risk.position_manager import compute_sl_move
from strategy.base_strategy import TradeSignal

HOUR = 3600
WARMUP = LTF_WINDOW + 1
BASE = 1.1000
SPREAD_POINTS = 10
SPREAD = 0.0001
SLIP = 0.00005
START = int(datetime(2026, 1, 7, tzinfo=timezone.utc).timestamp())  # La prima barra del test cade di lunedì

INFO = SimpleNamespace(
    volume_min=0.01, volume_max=100.0, volume_step=0.01,
    trade_tick_size=0.00001, digits=5, point=0.00001,
    trade_stops_level=0, trade_freeze_level=0,
    swap_mode=mt5.SYMBOL_SWAP_MODE_DISABLED, swap_long=0.0, swap_short=0.0,
    swap_rollover3days=3,
)
M1_DTYPE = [("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"), ("close", "f8"), ("spread", "i8")]


def fake_profit(order_type, symbol, volume, price_open, price_close):
    sign = 1 if order_type == mt5.ORDER_TYPE_BUY else -1
    return sign * (price_close - price_open) * volume * 100_000


def fake_margin(order_type, symbol, volume, price):
    return volume * 1_000


def signal(symbol="EURUSD", direction="buy", sl=1.0950, tp=1.1100, volume=0.05,
           strategy="trend_following", budget=50.0):
    return TradeSignal(
        symbol=symbol, strategy_name=strategy, direction=direction,
        entry_price=BASE, stop_loss=sl, take_profit=tp, volume=volume,
        regime="trending_bull", atr=0.001, r_r_ratio=2.0,
        confidence=75.0, trade_quality=70.0, risk_score=20.0,
        risk_budget=budget, risk_amount=25.0,
    )


def make_data(bars=(), symbol="EURUSD", info=INFO, spread=SPREAD_POINTS, htf_extra=0):
    """Riscaldamento piatto seguito dalle barre del test, ciascuna (open, high, low, close)."""
    flat = [(BASE, BASE + 0.0002, BASE - 0.0002, BASE)] * WARMUP
    rows = flat + list(bars)
    ltf = pd.DataFrame(rows, columns=["open", "high", "low", "close"])
    ltf["time"] = [START + i * HOUR for i in range(len(rows))]
    ltf["volume"] = 100
    ltf["spread"] = spread

    n_htf = HTF_WINDOW + 1 + htf_extra
    htf_end = START + WARMUP * HOUR
    htf = pd.DataFrame({
        "time": [htf_end + (i - n_htf) * 4 * HOUR + 4 * HOUR for i in range(n_htf)],
        "open": BASE, "high": BASE, "low": BASE, "close": BASE, "volume": 100, "spread": spread,
    })
    return SymbolData(symbol, ltf, htf, info)


def bar_time(index):
    """Tempo della barra del test con quell'indice, 0 = la prima dopo il riscaldamento."""
    return START + (WARMUP + index) * HOUR


class ScriptedManager:
    """Al posto delle strategie: restituisce i segnali previsti e registra cosa riceve."""

    script = {}
    calls = []

    def __init__(self, risk_manager, tracker, blocks):
        self.risk_manager = risk_manager
        self.tracker = tracker

    def get_signals(self, symbol, df_ltf, df_htf, spread_pct, open_positions, total_open_count, current_time):
        ScriptedManager.calls.append(SimpleNamespace(
            symbol=symbol, df_ltf=df_ltf, df_htf=df_htf, spread_pct=spread_pct,
            current_time=current_time, open_positions=open_positions,
        ))
        when = int(current_time.timestamp())
        return list(ScriptedManager.script.get((symbol, when), []))


def utc_key(index):
    return int(server_to_utc(bar_time(index)).timestamp())


class SimCase(unittest.TestCase):

    def setUp(self):
        for name, fake in (("order_calc_profit", fake_profit), ("order_calc_margin", fake_margin)):
            patcher = mock.patch(f"MetaTrader5.{name}", side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        ScriptedManager.script = {}
        ScriptedManager.calls = []

    def simulate(self, data, signals=None, balance=10_000.0, m1=None, slippage=0.5):
        """signals: {(simbolo, indice della barra): [segnali]}"""
        ScriptedManager.script = {(s, utc_key(i)): v for (s, i), v in (signals or {}).items()}
        if isinstance(data, SymbolData):
            data = {data.symbol: data}
        sim = PortfolioSimulator(
            data, balance, m1_fetcher=m1,
            strategy_manager_factory=ScriptedManager,
            slippage_spread_mult=slippage,
        )
        return sim.run(start_time=bar_time(0))

    def run_one(self, bars, sig=None, m1=None, **kwargs):
        sig = sig or signal()
        return self.simulate(make_data(bars), {("EURUSD", 0): [sig]}, m1=m1, **kwargs)


def quiet(price=BASE):
    return (price, price + 0.0002, price - 0.0002, price)


class EntryTest(SimCase):

    def test_buy_fills_at_next_open_plus_spread_and_slippage(self):
        result = self.run_one([quiet(1.1010), quiet(1.1010)])
        self.assertAlmostEqual(result.trades[0].entry_price, 1.1010 + SPREAD + SLIP)

    def test_sell_fills_at_next_open_minus_slippage(self):
        sig = signal(direction="sell", sl=1.1100, tp=1.0900)
        result = self.run_one([quiet(1.1010)], sig)
        self.assertAlmostEqual(result.trades[0].entry_price, 1.1010 - SLIP)

    def test_strategies_only_see_closed_bars(self):
        self.run_one([quiet()])
        call = ScriptedManager.calls[0]
        last_ltf = call.df_ltf["timestamp"].iloc[-1]
        self.assertEqual(last_ltf, pd.Timestamp(bar_time(0) - HOUR, unit="s"))
        self.assertEqual(len(call.df_ltf), LTF_WINDOW)
        self.assertEqual(len(call.df_htf), HTF_WINDOW)

    def test_h4_still_forming_is_excluded(self):
        data = make_data([quiet()])
        t = bar_time(0)
        # L'ultima H4 è aperta da 2 ore: non è finita e non deve arrivare alle strategie
        times = t - 2 * HOUR - 4 * HOUR * np.arange(HTF_WINDOW + 1, -1, -1)
        htf = pd.DataFrame({
            "time": times, "open": BASE, "high": BASE, "low": BASE, "close": BASE, "volume": 1,
        })
        data.htf_times = times
        data._htf_frame = SymbolData._strategy_frame(htf)
        _, df_htf = data.windows_before(WARMUP)
        self.assertEqual(df_htf["timestamp"].iloc[-1], pd.Timestamp(t - 6 * HOUR, unit="s"))
        self.assertEqual(len(df_htf), HTF_WINDOW)

    def test_decision_uses_utc_not_server_time(self):
        self.run_one([quiet()])
        self.assertEqual(ScriptedManager.calls[0].current_time, server_to_utc(bar_time(0)))

    def test_spread_of_zero_means_missing_data(self):
        ltf = pd.DataFrame({
            "time": [0, HOUR, 2 * HOUR], "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
            "volume": 1, "spread": [0, 12, 0],
        })
        spread = SymbolData._resolve_spread(ltf, 0.00001, 0.02)
        self.assertAlmostEqual(spread[0], 12 * 0.00001)
        self.assertAlmostEqual(spread[2], 12 * 0.00001)

    def test_gap_past_the_stop_rejects_the_entry(self):
        result = self.run_one([quiet(1.0900)])
        self.assertEqual(result.trades, [])
        self.assertEqual(result.rejections["invalid_stop_side"], 1)

    def test_volume_is_reduced_when_price_moved_from_the_stop(self):
        # 0.05 lotti a 1.1101 rischiano più di 50: il volume scende, non resta invariato
        result = self.run_one([quiet(1.1101), quiet(1.1101)], signal(tp=1.1300, volume=0.05, budget=50))
        self.assertAlmostEqual(result.trades[0].volume, 0.03)

    def test_entry_needing_more_margin_than_equity_is_rejected(self):
        result = self.run_one([quiet()], signal(volume=5.0, budget=100_000), balance=1_000.0)
        self.assertEqual(result.trades, [])
        self.assertEqual(result.rejections["not_enough_margin"], 1)


class ExitTest(SimCase):

    def test_stop_loss_closes_with_adverse_slippage(self):
        result = self.run_one([(BASE, BASE + 0.0002, 1.0940, 1.0960)])
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, "stop_loss")
        self.assertAlmostEqual(trade.exit_price, 1.0950 - SLIP)
        self.assertLess(trade.r_multiple, -1.0)

    def test_take_profit_closes_at_level_only_once(self):
        bars = [(BASE, 1.1110, BASE, 1.1105), (1.1105, 1.1200, 1.1000, 1.1100), quiet(1.09)]
        result = self.run_one(bars)
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].exit_reason, "take_profit")
        self.assertAlmostEqual(result.trades[0].exit_price, 1.1100)

    def test_sl_and_tp_same_bar_without_m1_takes_worst_case(self):
        result = self.run_one([(BASE, 1.1110, 1.0940, BASE), quiet(1.2)])
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].exit_reason, "stop_loss")
        self.assertEqual(result.m1_missing, 1)

    def m1_rates(self, rows):
        t = bar_time(0)
        return np.array(
            [(t + 60 * n, o, h, l, c, SPREAD_POINTS) for n, (o, h, l, c) in enumerate(rows)],
            dtype=M1_DTYPE,
        )

    def test_m1_decides_when_tp_comes_first(self):
        rates = self.m1_rates([(BASE, 1.1110, BASE, 1.1050), (1.1050, 1.1060, 1.0940, 1.0950)])
        result = self.run_one([(BASE, 1.1110, 1.0940, BASE), quiet(1.2)], m1=lambda s, t: rates)
        self.assertEqual(result.trades[0].exit_reason, "take_profit")
        self.assertEqual(result.m1_resolved, 1)

    def test_m1_decides_when_sl_comes_first(self):
        rates = self.m1_rates([(BASE, BASE, 1.0940, 1.0950), (1.0950, 1.1110, 1.0950, 1.1100)])
        result = self.run_one([(BASE, 1.1110, 1.0940, BASE), quiet(1.2)], m1=lambda s, t: rates)
        self.assertEqual(result.trades[0].exit_reason, "stop_loss")

    def test_both_levels_in_one_m1_candle_takes_worst_case(self):
        rates = self.m1_rates([(BASE, 1.1110, 1.0940, BASE)])
        result = self.run_one([(BASE, 1.1110, 1.0940, BASE), quiet(1.2)], m1=lambda s, t: rates)
        self.assertEqual(result.trades[0].exit_reason, "stop_loss")

    def test_incomplete_m1_are_not_trusted(self):
        rates = self.m1_rates([(BASE, 1.1110, BASE, 1.1100)])  # Non arrivano al minimo H1
        result = self.run_one([(BASE, 1.1110, 1.0940, BASE), quiet(1.2)], m1=lambda s, t: rates)
        self.assertEqual(result.trades[0].exit_reason, "stop_loss")
        self.assertEqual(result.m1_missing, 1)

    def test_gap_past_stop_fills_at_the_open(self):
        bars = [quiet(), (1.0900, 1.0920, 1.0890, 1.0910)]
        result = self.run_one(bars)
        self.assertEqual(result.trades[0].exit_reason, "stop_loss")
        self.assertAlmostEqual(result.trades[0].exit_price, 1.0900 - SLIP)

    def test_gap_past_tp_wins_over_a_later_stop_touch(self):
        bars = [quiet(), (1.1150, 1.1160, 1.0900, 1.1000)]
        result = self.run_one(bars)
        self.assertEqual(result.trades[0].exit_reason, "take_profit")
        self.assertAlmostEqual(result.trades[0].exit_price, 1.1100)

    def test_sell_exits_on_the_ask(self):
        sig = signal(direction="sell", sl=1.1050, tp=1.0950)
        # Il bid tocca il TP ma l'ask no: la posizione resta aperta fino a fine dati
        result = self.run_one([(BASE, BASE, 1.0950, 1.0990)], sig)
        self.assertEqual(result.trades[0].exit_reason, "end_of_data")
        # L'ask tocca lo SL anche se il bid resta sotto
        result = self.run_one([(BASE, 1.1050, BASE - 0.0002, BASE)], sig)
        self.assertEqual(result.trades[0].exit_reason, "stop_loss")

    def test_open_position_is_closed_at_end_of_data(self):
        result = self.run_one([quiet(), quiet()])
        self.assertEqual(result.trades[0].exit_reason, "end_of_data")
        self.assertEqual(result.equity_curve[-1].balance, result.final_balance)

    def test_entry_bar_can_hit_the_stop(self):
        result = self.run_one([(BASE, BASE, 1.0940, 1.0945), quiet()])
        self.assertEqual(result.trades[0].exit_reason, "stop_loss")
        self.assertEqual(result.trades[0].bars_held, 1)


class StopManagementTest(SimCase):

    def test_trailing_keeps_working_after_break_even(self):
        """Regressione P0.2: dopo il break-even il rischio iniziale non diventa zero."""
        bars = [
            quiet(),
            (BASE, 1.1060, BASE, 1.1055),   # Oltre 1R: break-even
            (1.1055, 1.1115, 1.1050, 1.1110),   # Oltre 2R: trailing
            (1.1110, 1.1130, 1.1110, 1.1125),
            (1.1125, 1.1125, 1.1000, 1.1005),   # Ritorno: esce sullo stop spostato
        ]
        result = self.run_one(bars, signal(tp=1.1500, volume=0.05))
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, "trailing_stop")
        self.assertGreater(trade.pnl, 0)
        self.assertGreater(trade.exit_price, trade.entry_price)
        self.assertEqual(trade.stop_loss, 1.0950)  # SL iniziale, per l'R-multiple

    def test_intrabar_high_alone_does_not_move_the_stop(self):
        bars = [(BASE, 1.1090, BASE, BASE), (BASE, BASE, 1.0940, 1.0960)]
        result = self.run_one(bars, signal(tp=1.1500))
        self.assertEqual(result.trades[0].exit_reason, "stop_loss")

    def test_shared_rule_returns_none_when_nothing_changes(self):
        move = compute_sl_move(
            is_buy=True, price_open=1.1, initial_sl=1.095, current_sl=1.095,
            current_price=1.101, atr=0.001, strat_params=config.STRAT_TREND, sym_info=INFO,
        )
        self.assertIsNone(move)

    def test_shared_rule_works_with_stop_already_at_entry(self):
        move = compute_sl_move(
            is_buy=True, price_open=1.1, initial_sl=1.095, current_sl=1.1,
            current_price=1.112, atr=0.001, strat_params=config.STRAT_TREND, sym_info=INFO,
        )
        self.assertEqual(move.stage, "TRAILING")
        self.assertAlmostEqual(move.target, 1.111)


class SwapAndCostTest(SimCase):

    def swap_info(self, **kwargs):
        values = dict(vars(INFO))
        values.update(swap_mode=mt5.SYMBOL_SWAP_MODE_POINTS, swap_long=-10.0, swap_short=5.0)
        values.update(kwargs)
        return SimpleNamespace(**values)

    def run_days(self, info, hours, direction="buy"):
        bars = [quiet()] * hours
        sl, tp = (1.0950, 1.1100) if direction == "buy" else (1.1050, 1.0900)
        data = make_data(bars, info=info)
        sig = signal(direction=direction, sl=sl, tp=tp, volume=1.0, budget=1000)
        return self.simulate(data, {("EURUSD", 0): [sig]}, balance=100_000.0)

    def first_midnight_hours(self):
        """Ore tra la prima barra del test e la mezzanotte successiva."""
        return 24 - datetime.fromtimestamp(bar_time(0), tz=timezone.utc).hour

    def test_points_swap_charged_each_night(self):
        hours = self.first_midnight_hours() + 1
        info = self.swap_info(swap_rollover3days=6)  # Mai nei giorni del test
        trade = self.run_days(info, hours).trades[0]
        self.assertAlmostEqual(trade.swap, -1.0 * 10 * 0.00001 * 100_000, places=2)
        self.assertAlmostEqual(trade.pnl, trade.gross_pnl + trade.swap, places=2)

    def test_positive_swap_is_credited(self):
        hours = self.first_midnight_hours() + 1
        info = self.swap_info(swap_rollover3days=6)
        trade = self.run_days(info, hours, direction="sell").trades[0]
        self.assertAlmostEqual(trade.swap, 5 * 0.00001 * 100_000, places=2)

    def test_triple_swap_day(self):
        hours = self.first_midnight_hours() + 1
        start_day = datetime.fromtimestamp(bar_time(0), tz=timezone.utc)
        mt5_weekday = (start_day.weekday() + 1) % 7
        info = self.swap_info(swap_rollover3days=mt5_weekday)
        trade = self.run_days(info, hours).trades[0]
        self.assertAlmostEqual(trade.swap, -3 * 10 * 0.00001 * 100_000, places=2)

    def test_interest_swap_uses_open_price(self):
        hours = self.first_midnight_hours() + 1
        info = self.swap_info(swap_mode=mt5.SYMBOL_SWAP_MODE_INTEREST_OPEN, swap_long=-3.6, swap_rollover3days=6)
        trade = self.run_days(info, hours).trades[0]
        expected = -trade.entry_price * 3.6 / 100 / 360 * 100_000
        self.assertAlmostEqual(trade.swap, expected, places=1)

    def test_no_swap_on_saturday_and_sunday(self):
        # Da venerdì a lunedì passano tre mezzanotti, ma solo quella di venerdì si paga
        friday = datetime(2026, 1, 9, 22, tzinfo=timezone.utc)
        sim = PortfolioSimulator({"EURUSD": make_data()}, 1000.0, strategy_manager_factory=ScriptedManager)
        sim._positions = [SimpleNamespace(is_buy=True, swap=0.0, symbol="EURUSD", volume=1.0, entry=1.1)]
        info = self.swap_info(swap_rollover3days=6)
        sim._data = {"EURUSD": SimpleNamespace(sym_info=info)}
        monday = friday + timedelta(days=2, hours=4)
        sim._charge_rollovers(int(friday.timestamp()), int(monday.timestamp()))
        self.assertAlmostEqual(sim._positions[0].swap, -10 * 0.00001 * 100_000, places=2)

    def test_commission_is_per_lot_and_per_side(self):
        with mock.patch.dict(config.BT_COMMISSION_PER_LOT_SIDE, {"EURUSD": 3.0}):
            trade = self.run_one([quiet(), quiet()], signal(volume=0.05)).trades[0]
        self.assertAlmostEqual(trade.commission, 0.30)
        self.assertAlmostEqual(trade.pnl, trade.gross_pnl - 0.30, places=2)

    def test_spread_and_slippage_costs_are_reported(self):
        trade = self.run_one([(BASE, BASE, 1.0940, 1.0945)]).trades[0]
        value_per_price = trade.risk_amount / abs(trade.entry_price - trade.stop_loss)
        self.assertAlmostEqual(trade.spread_cost, SPREAD * value_per_price, places=2)
        self.assertAlmostEqual(trade.slippage_cost, 2 * SLIP * value_per_price, places=2)


class PortfolioTest(SimCase):

    def symbols(self, count, bars):
        return {f"S{n}": make_data(bars, symbol=f"S{n}") for n in range(count)}

    def test_global_position_limit_spans_all_symbols(self):
        data = self.symbols(6, [quiet(), quiet()])
        signals = {(s, 0): [signal(symbol=s)] for s in data}
        result = self.simulate(data, signals, balance=100_000.0)
        self.assertEqual(len(result.trades), config.MAX_OPEN_TRADES)

    def test_position_limit_is_rechecked_within_the_same_symbol(self):
        data = {"S0": make_data([quiet(), quiet()], symbol="S0")}
        strategies = ["trend_following", "pullback_trend", "breakout"]
        signals = {("S0", 0): [signal(symbol="S0", strategy=name) for name in strategies]}
        result = self.simulate(data, signals, balance=100_000.0)
        self.assertEqual(len(result.trades), config.MAX_POSITIONS_PER_SYMBOL)
        self.assertEqual(result.rejections["max_positions_per_symbol"], 1)

    def test_one_position_per_symbol_and_strategy(self):
        bars = [quiet()] * 3
        signals = {("EURUSD", 0): [signal()], ("EURUSD", 1): [signal()]}
        result = self.simulate(make_data(bars), signals)
        self.assertEqual(len(result.trades), 1)

    def test_open_positions_are_visible_to_the_other_symbols(self):
        data = self.symbols(2, [quiet(), quiet()])
        self.simulate(data, {("S0", 0): [signal(symbol="S0")]})
        later = [c for c in ScriptedManager.calls if c.symbol == "S1"][0]
        self.assertEqual([p["symbol"] for p in later.open_positions], ["S0"])

    def test_sizing_capital_follows_the_balance(self):
        bars = [(BASE, BASE, 1.0940, 1.0945), quiet(), quiet()]
        signals = {("EURUSD", 0): [signal()], ("EURUSD", 2): [signal()]}
        result = self.simulate(make_data(bars), signals)
        first, second = result.trades
        self.assertEqual(first.balance_at_entry, 10_000.0)
        self.assertAlmostEqual(second.balance_at_entry, 10_000.0 + first.pnl, places=2)

    def test_balance_and_equity_curve_are_dynamic(self):
        bars = [quiet(), (BASE, BASE, 1.0970, 1.0980), quiet()]
        result = self.simulate(make_data(bars), {("EURUSD", 0): [signal()]})
        point = result.equity_curve[1]
        self.assertEqual(point.balance, 10_000.0)
        self.assertLess(point.equity, 10_000.0)
        self.assertLess(point.equity_low, point.equity)

    def test_daily_limit_blocks_then_resets_on_simulated_day(self):
        # Perdita oltre il 3% giornaliero, poi 30 ore di mercato piatto
        bars = [(BASE, BASE, 1.0940, 1.0945)] + [quiet()] * 30
        big = signal(volume=0.80, budget=1000)
        result = self.simulate(make_data(bars), {("EURUSD", 0): [big]}, balance=10_000.0)
        self.assertGreater(result.blocked_hours["daily_loss_limit"], 0)
        self.assertLess(result.blocked_hours["daily_loss_limit"], 30)

    def test_drawdown_kill_switch_is_permanent_and_reported(self):
        bars = [(BASE, BASE, 1.0940, 1.0945)] + [quiet()] * 100
        big = signal(volume=2.0, budget=2000)
        later = {("EURUSD", 90): [signal()]}
        result = self.simulate(make_data(bars), {("EURUSD", 0): [big], **later}, balance=10_000.0)
        self.assertIsNotNone(result.halted_at)
        self.assertIn("drawdown", result.halt_reason)
        self.assertEqual(len(result.trades), 1)

    def test_four_consecutive_losses_pause_on_simulated_time(self):
        losing = (BASE, BASE, 1.0940, 1.0945)
        bars = [losing, losing, losing, losing] + [quiet()] * 10
        signals = {("EURUSD", i): [signal(budget=100, volume=0.01)] for i in range(4)}
        result = self.simulate(make_data(bars), signals, balance=100_000.0)
        self.assertEqual(result.blocked_hours["consecutive_losses_pause"], config.RUIN_PAUSE_HOURS - 1)

    def test_run_is_repeatable(self):
        bars = [quiet(), (BASE, 1.1110, BASE, 1.1105), quiet()]
        data = make_data(bars)
        signals = {("EURUSD", 0): [signal()]}
        first = self.simulate(data, signals)
        second = self.simulate(data, signals)
        self.assertEqual(first.final_balance, second.final_balance)

    def test_end_time_stops_the_simulation(self):
        data = make_data([quiet()] * 5)
        sim = PortfolioSimulator({"EURUSD": data}, 1000.0, strategy_manager_factory=ScriptedManager)
        result = sim.run(start_time=bar_time(0), end_time=bar_time(2))
        self.assertEqual(len(result.equity_curve), 2)

    def test_live_state_files_are_never_touched(self):
        with mock.patch("self_improve.tracker.PerformanceTracker._save_state") as save, \
             mock.patch("self_improve.tracker.PerformanceTracker._load_state") as load, \
             mock.patch("risk.risk_manager.RiskManager._load_state") as load_risk:
            result = self.run_one([(BASE, BASE, 1.0940, 1.0945)])
        self.assertEqual(len(result.trades), 1)
        save.assert_not_called()
        load.assert_not_called()
        load_risk.assert_not_called()

    def test_rejection_reasons_are_grouped(self):
        self.assertEqual(_reason_key("min_lot_risk_15.63_over_budget_9.50"), "min_lot_risk_over_budget")
        self.assertEqual(_reason_key("poor_rr_0.83"), "poor_rr")
        self.assertEqual(_reason_key("halt_drawdown_8.20pct"), "halt_drawdown")


class ServerTimeTest(unittest.TestCase):

    def label(self, *args):
        return int(datetime(*args, tzinfo=timezone.utc).timestamp())

    def test_winter_offset_is_two_hours(self):
        self.assertEqual(
            server_to_utc(self.label(2026, 1, 15, 12)),
            datetime(2026, 1, 15, 10, tzinfo=timezone.utc),
        )

    def test_summer_offset_is_three_hours(self):
        self.assertEqual(
            server_to_utc(self.label(2026, 7, 15, 12)),
            datetime(2026, 7, 15, 9, tzinfo=timezone.utc),
        )

    def test_offset_follows_us_daylight_saving_not_european(self):
        # Il 2026-10-28 l'Europa è già all'ora solare, gli USA non ancora
        self.assertEqual(
            server_to_utc(self.label(2026, 10, 28, 12)),
            datetime(2026, 10, 28, 9, tzinfo=timezone.utc),
        )


class FetchM1Test(unittest.TestCase):

    def test_requests_the_exact_hour_with_aware_datetimes(self):
        hour = bar_time(0)
        rates = np.array(
            [(hour - 60, 1, 1, 1, 1, 0), (hour, 1, 1, 1, 1, 0), (hour + HOUR, 1, 1, 1, 1, 0)],
            dtype=M1_DTYPE,
        )
        with mock.patch("MetaTrader5.copy_rates_range", return_value=rates) as copy_rates, \
             mock.patch("MetaTrader5.copy_rates_from") as copy_from:
            result = historical_runner.fetch_m1("EURUSD", hour)

        copy_from.assert_not_called()
        _, timeframe, start, end = copy_rates.call_args.args
        self.assertEqual(timeframe, mt5.TIMEFRAME_M1)
        self.assertEqual(start.tzinfo, timezone.utc)
        self.assertEqual(int(start.timestamp()), hour)
        self.assertLess(int(end.timestamp()), hour + HOUR)
        self.assertEqual(result["time"].tolist(), [hour])

    def test_missing_data_returns_none(self):
        with mock.patch("MetaTrader5.copy_rates_range", return_value=None):
            self.assertIsNone(historical_runner.fetch_m1("EURUSD", bar_time(0)))


# ─── Metriche, walk-forward, Monte Carlo ──────────────────────────────────────

def stub_trade(pnl=0.0, r=0.0, risk=10.0, balance=1000.0):
    return SimpleNamespace(
        pnl=pnl, r_multiple=r, gross_pnl=pnl, swap=0.0, commission=0.0,
        spread_cost=0.0, slippage_cost=0.0, risk_amount=risk, balance_at_entry=balance,
        was_winner=pnl > 0,
    )


def point(day, equity, low=None, balance=None):
    return SimpleNamespace(
        time=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=day),
        balance=balance if balance is not None else equity,
        equity=equity,
        equity_low=low if low is not None else equity,
    )


class MetricsTest(unittest.TestCase):

    def test_drawdown_counts_losses_before_first_peak(self):
        curve = [point(0, 900), point(1, 800), point(2, 950)]
        metrics = compute_metrics([stub_trade(-50, -1)], curve, 1000.0)
        self.assertAlmostEqual(metrics["max_drawdown_pct"], 20.0)

    def test_drawdown_uses_worst_intrabar_equity(self):
        curve = [point(0, 1000, low=850), point(1, 1000)]
        metrics = compute_metrics([], curve, 1000.0)
        self.assertAlmostEqual(metrics["max_drawdown_pct"], 15.0)

    def test_return_is_relative_to_given_capital(self):
        curve = [point(0, 1000), point(365, 1100)]
        metrics = compute_metrics([stub_trade(100, 2)], curve, 2000.0)
        self.assertAlmostEqual(metrics["return_pct"], 5.0)

    def test_profit_factor_and_expectancy(self):
        trades = [stub_trade(30, 3), stub_trade(-10, -1), stub_trade(0, 0)]
        metrics = compute_metrics(trades, [point(0, 1020)], 1000.0)
        self.assertAlmostEqual(metrics["profit_factor"], 3.0)
        self.assertAlmostEqual(metrics["expectancy_r"], 2 / 3)
        self.assertAlmostEqual(metrics["win_rate"], 1 / 3)

    def test_no_trades_does_not_divide_by_zero(self):
        metrics = compute_metrics([], [], 1000.0)
        self.assertEqual(metrics["trades"], 0)
        self.assertEqual(metrics["profit_factor"], 0.0)
        self.assertEqual(metrics["max_drawdown_pct"], 0.0)


class WindowsTest(unittest.TestCase):

    def test_oos_windows_are_contiguous_and_stop_before_holdout(self):
        windows, holdout = build_windows(0, 1_000_000, 5, 0.30, 0.20)
        for previous, current in zip(windows, windows[1:]):
            self.assertEqual(previous.oos_end, current.oos_start)
        self.assertEqual(windows[-1].oos_end, holdout.oos_start)
        self.assertEqual(holdout.oos_start, 800_000)
        self.assertEqual(holdout.oos_end, 1_000_000)
        self.assertEqual(windows[0].is_start, 0)

    def test_in_sample_always_ends_where_out_of_sample_begins(self):
        windows, holdout = build_windows(0, 1_000_000, 5, 0.30, 0.20)
        for window in windows + [holdout]:
            self.assertEqual(window.is_end, window.oos_start)
            self.assertLess(window.is_start, window.is_end)

    def test_oos_ratio_is_respected(self):
        windows, _ = build_windows(0, 1_000_000, 5, 0.30, 0.20)
        w = windows[0]
        ratio = (w.oos_end - w.oos_start) / (w.oos_end - w.is_start)
        self.assertAlmostEqual(ratio, 0.30, places=2)

    def test_invalid_arguments(self):
        for args in ((0, 10, 0, 0.3, 0.2), (0, 10, 5, 1.0, 0.2), (0, 10, 5, 0.3, 1.0), (10, 0, 5, 0.3, 0.2)):
            with self.assertRaises(ValueError):
                build_windows(*args)


class ParamsTest(unittest.TestCase):

    def test_grid_starts_from_current_configuration(self):
        grid = expand_grid({"a": [0, 5], "b": [1.0, 2.0]})
        self.assertEqual(len(grid), 4)
        self.assertEqual(grid[0], {"a": 0, "b": 1.0})
        self.assertEqual(expand_grid({}), [{}])

    def test_apply_params_leaves_live_config_untouched(self):
        before = copy.deepcopy(config.STRAT_TREND)
        blocks = apply_params([config.STRAT_TREND], {"min_confidence_offset": 5, "tp_atr_scale": 1.25})
        self.assertEqual(config.STRAT_TREND, before)
        self.assertEqual(blocks[0]["min_confidence"], before["min_confidence"] + 5)
        self.assertAlmostEqual(blocks[0]["tp_atr_multiplier"], before["tp_atr_multiplier"] * 1.25)

    def test_apply_params_respects_tuning_bounds(self):
        block = {"name": "x", "min_confidence": 80, "tp_atr_multiplier": 5.5}
        result = apply_params([block], {"min_confidence_offset": 5, "tp_atr_scale": 2.0})[0]
        self.assertEqual(result["min_confidence"], config.SELF_IMPROVE_BOUNDS["min_confidence"][1])
        self.assertEqual(result["tp_atr_multiplier"], config.SELF_IMPROVE_BOUNDS["tp_atr_multiplier"][1])


class WalkForwardTest(unittest.TestCase):

    GRID = {"p": ["good_is", "good_oos"]}

    def make_run(self, calls):
        """good_is vince solo su IS, good_oos solo su OOS: una scelta corretta non sa di OOS."""
        windows, holdout = build_windows(0, 1_000_000, 2, 0.30, 0.20)
        oos_ranges = {(w.oos_start, w.oos_end) for w in windows + [holdout]}

        def run(start, end, params, balance):
            calls.append((start, end, params["p"], balance))
            is_oos = (start, end) in oos_ranges
            winner = "good_oos" if is_oos else "good_is"
            trades = []
            for n in range(40):
                wins = params["p"] == winner
                pnl, r = (20.0, 2.0) if (wins and n % 4) or (not wins and n % 4 == 0) else (-10.0, -1.0)
                trades.append(stub_trade(pnl, r))
            net = sum(t.pnl for t in trades)
            return SimpleNamespace(
                trades=trades,
                equity_curve=[point(0, balance + net)],
                final_balance=balance + net,
            )

        return run

    def walk(self, calls, **kwargs):
        options = dict(param_grid=self.GRID, n_folds=2, oos_ratio=0.30, holdout_ratio=0.20)
        options.update(kwargs)
        return WalkForward(self.make_run(calls), **options).run(0, 1_000_000, 1000.0)

    def test_parameters_are_chosen_only_on_in_sample(self):
        result = self.walk([])
        for fold in result.folds:
            self.assertEqual(fold.params["p"], "good_is")
        self.assertEqual(result.holdout_params["p"], "good_is")

    def test_each_oos_runs_once_with_the_chosen_variant(self):
        calls = []
        result = self.walk(calls)
        for fold in result.folds:
            w = fold.window
            oos_calls = [c for c in calls if c[0] == w.oos_start and c[1] == w.oos_end]
            self.assertEqual(len(oos_calls), 1)
            self.assertEqual(oos_calls[0][2], fold.params["p"])

    def test_holdout_never_enters_a_selection_and_runs_once(self):
        calls = []
        self.walk(calls)
        holdout_start = 800_000
        self.assertEqual(len([c for c in calls if c[1] > holdout_start]), 1)

    def test_balance_carries_across_oos_windows(self):
        calls = []
        result = self.walk(calls)
        first, second = result.folds
        first_oos = next(c for c in calls if c[0] == first.window.oos_start and c[1] == first.window.oos_end)
        second_oos = next(c for c in calls if c[0] == second.window.oos_start and c[1] == second.window.oos_end)
        self.assertEqual(first_oos[3], 1000.0)
        self.assertEqual(second_oos[3], 1000.0 + first.oos_metrics["net_pnl"])
        self.assertEqual(result.oos_metrics["trades"], 80)

    def test_too_few_trades_keeps_current_configuration(self):
        result = self.walk([], min_is_trades=1000)
        for fold in result.folds:
            self.assertEqual(fold.params["p"], "good_is")  # Primo valore della griglia

    def test_overfit_is_flagged_when_oos_degrades(self):
        # Griglia con la sola variante che vince su IS: su OOS perde
        result = self.walk([], param_grid={"p": ["good_is"]})
        self.assertEqual(result.overfit_risk, "high")


class MonteCarloTest(unittest.TestCase):

    def test_same_seed_gives_same_result(self):
        trades = [stub_trade(r=r) for r in (2, -1, 1, -1, 3, -1, -1, 2, -1, 1, 2, -1)]
        self.assertEqual(monte_carlo(trades, 1000.0, runs=50, seed=7), monte_carlo(trades, 1000.0, runs=50, seed=7))

    def test_sizing_follows_current_balance(self):
        # Tutti persi con rischio 10%: composto 0.9^12, non -120% lineare
        trades = [stub_trade(r=-1.0, risk=100.0, balance=1000.0) for _ in range(12)]
        stats = monte_carlo(trades, 1000.0, runs=5, ruin_balance_pct=1.0)
        self.assertAlmostEqual(stats.median_final_balance, 1000.0 * 0.9 ** 12, places=1)
        self.assertEqual(stats.prob_of_ruin, 0.0)

    def test_risk_fraction_comes_from_each_trade(self):
        trades = [stub_trade(r=1.0, risk=5.0, balance=500.0) for _ in range(10)]
        stats = monte_carlo(trades, 1000.0, runs=5)
        self.assertAlmostEqual(stats.median_final_balance, 1000.0 * 1.01 ** 10, places=1)

    def test_ruin_is_balance_below_threshold_not_a_drawdown(self):
        trades = [stub_trade(r=-1.0, risk=100.0, balance=1000.0) for _ in range(12)]
        stats = monte_carlo(trades, 1000.0, runs=5, ruin_balance_pct=50.0, drawdown_limit_pct=8.0)
        self.assertEqual(stats.prob_of_ruin, 1.0)
        self.assertEqual(stats.prob_drawdown_limit, 1.0)

        mild = [stub_trade(r=-1.0, risk=10.0, balance=1000.0) for _ in range(12)]
        stats = monte_carlo(mild, 1000.0, runs=5, ruin_balance_pct=10.0, drawdown_limit_pct=8.0)
        self.assertEqual(stats.prob_of_ruin, 0.0)
        self.assertEqual(stats.prob_drawdown_limit, 1.0)

    def test_too_few_trades_is_reported(self):
        stats = monte_carlo([stub_trade(r=1.0)], 1000.0)
        self.assertFalse(stats.sufficient_data)
        self.assertEqual(stats.runs, 0)


class RunnerTest(unittest.TestCase):

    def test_infinite_values_are_valid_json(self):
        self.assertEqual(
            historical_runner._json_safe({"a": float("inf"), "b": [float("nan"), 1.0]}),
            {"a": None, "b": [None, 1.0]},
        )

    def test_argument_validation(self):
        with self.assertRaises(ValueError):
            historical_runner.HistoricalRunner(years=0)
        with self.assertRaises(ValueError):
            historical_runner.HistoricalRunner(initial_balance=-1)

    def test_grouped_report_has_costs_per_strategy(self):
        trades = [
            SimpleNamespace(strategy_name="a", pnl=10.0, r_multiple=1.0, spread_cost=1.0,
                            slippage_cost=0.5, swap=-0.1, commission=0.0, gross_pnl=10.1, risk_amount=10.0),
            SimpleNamespace(strategy_name="a", pnl=-5.0, r_multiple=-1.0, spread_cost=1.0,
                            slippage_cost=0.5, swap=0.0, commission=0.0, gross_pnl=-5.0, risk_amount=5.0),
        ]
        group = historical_runner.HistoricalRunner._grouped(trades, "strategy_name", 1000.0)["a"]
        self.assertEqual(group["trades"], 2)
        self.assertEqual(group["spread_cost"], 2.0)
        self.assertAlmostEqual(group["profit_factor"], 2.0)

    def test_log_of_the_bot_is_kept_separate(self):
        original = config.LOG_FILE, config.LOG_LEVEL
        self.addCleanup(lambda: (setattr(config, "LOG_FILE", original[0]), setattr(config, "LOG_LEVEL", original[1])))
        historical_runner._separate_bot_log()
        self.assertEqual(os.path.basename(config.LOG_FILE), "backtest.log")
