from datetime import datetime, timedelta, timezone
import unittest
from unittest import mock

from backtest.demo_replay import bot_sessions, compare
from backtest.historical_runner import HistoricalRunner
from backtest.portfolio import PortfolioSimulator, server_to_utc
from app.services import BacktestRunner
from tests.test_backtest import ScriptedManager, SimCase, bar_time, make_data, quiet, signal, utc_key

UTC = timezone.utc
NOW = datetime(2026, 11, 6, 12, tzinfo=UTC)


class SessionsTest(unittest.TestCase):

    def test_real_sessions_in_utc_and_paper_ignored(self):
        lines = [
            "2026-11-04 14:09:43 | Bot avviato | dataset demo | paper False | balance 4907.41\n",
            "2026-11-04 19:56:45 | Bot fermato in modo ordinato.\n",
            "2026-11-04 19:58:06 | Bot avviato | dataset demo | paper True | balance 4907.41\n",
            "2026-11-04 19:58:30 | Bot fermato in modo ordinato.\n",
            "2026-11-05 08:48:39 | Bot avviato | dataset demo | paper False | balance 4907.41\n",
            "2026-11-05 10:00:00 | Aperto GBPUSD BUY [trend_following] 0.03 lotti, ticket 1\n",
            "2026-11-05 19:59:02 | Bot fermato in modo ordinato.\n",
        ]
        sessions = bot_sessions(lines, "demo", NOW)
        # Novembre: Roma = UTC + 1
        self.assertEqual(sessions, [
            (datetime(2026, 11, 4, 13, 9, 43, tzinfo=UTC), datetime(2026, 11, 4, 18, 56, 45, tzinfo=UTC)),
            (datetime(2026, 11, 5, 7, 48, 39, tzinfo=UTC), datetime(2026, 11, 5, 18, 59, 2, tzinfo=UTC)),
        ])

    def test_crash_closes_the_session_and_restart_opens_a_new_one(self):
        lines = [
            "2026-11-05 08:00:00 | Bot avviato | dataset demo | paper False | balance 1\n",
            "2026-11-05 09:00:00 | Il bot si è fermato per un errore: ValueError: x\n",
            "2026-11-05 09:00:10 | Il bot si è chiuso con codice 1. Riavvio tra 10 secondi.\n",
            "2026-11-05 09:00:20 | Bot avviato | dataset demo | paper False | balance 1\n",
        ]
        sessions = bot_sessions(lines, "demo", NOW)
        self.assertEqual(len(sessions), 2)
        self.assertEqual(sessions[0][1], datetime(2026, 11, 5, 8, 0, tzinfo=UTC))
        self.assertEqual(sessions[1], (datetime(2026, 11, 5, 8, 0, 20, tzinfo=UTC), NOW))

    def test_start_without_stop_line_ends_at_the_next_start(self):
        lines = [
            "2026-11-05 08:00:00 | Bot avviato | dataset demo | paper False | balance 1\n",
            "2026-11-05 12:00:00 | Bot avviato | dataset demo | paper False | balance 1\n",
            "2026-11-05 13:00:00 | Bot fermato in modo ordinato.\n",
        ]
        sessions = bot_sessions(lines, "demo", NOW)
        self.assertEqual([s[1].hour for s in sessions], [11, 12])

    def test_other_dataset_is_ignored(self):
        lines = ["2026-11-05 08:00:00 | Bot avviato | dataset live | paper False | balance 1\n"]
        self.assertEqual(bot_sessions(lines, "demo", NOW), [])


def live_row(**fields):
    row = {
        "symbol": "GBPUSD", "strategy": "trend_following", "direction": "BUY", "open_time": "2026-11-05T09:00:00",
        "close_time": "2026-11-05T11:37:30+00:00", "ticket": 1, "entry": 1.34821, "stop_loss": 1.34529,
        "take_profit": 1.35302, "lot_size": 0.03, "exit_reason": "stop_loss", "exit_price": 1.34529, "pnl": -7.81,
    }
    row.update(fields)
    return row


def sim_trade(**fields):
    trade = {
        "symbol": "GBPUSD", "strategy_name": "trend_following", "direction": "BUY",
        "entry_time": datetime(2026, 11, 5, 9, tzinfo=UTC), "entry_price": 1.34819, "stop_loss": 1.34529,
        "take_profit": 1.35302, "volume": 0.03, "exit_reason": "stop_loss", "exit_price": 1.34527, "pnl": -7.74,
    }
    trade.update(fields)
    return trade


class CompareTest(unittest.TestCase):

    def test_same_trade_is_equal_despite_small_price_differences(self):
        result = compare([sim_trade()], [live_row()])
        self.assertEqual(result["counts"]["uguale"], 1)

    def test_different_volume_and_stop_are_reported(self):
        result = compare([sim_trade(volume=0.04, stop_loss=1.3440)], [live_row()])
        row = result["trades"][0]
        self.assertEqual(row["status"], "diverso")
        self.assertEqual(row["differences"], ["volume", "stop_loss"])

    def test_unmatched_trades_on_both_sides(self):
        result = compare(
            [sim_trade(entry_time=datetime(2026, 11, 5, 14, tzinfo=UTC))],
            [live_row()],
        )
        self.assertEqual(result["counts"]["solo_live"], 1)
        self.assertEqual(result["counts"]["solo_backtest"], 1)

    def test_open_live_trade_compares_only_the_entry(self):
        result = compare(
            [sim_trade(exit_reason="end_of_data")],
            [live_row(close_time=None, exit_reason=None, exit_price=None, pnl=None)],
        )
        self.assertEqual(result["trades"][0]["status"], "uguale")

    def test_order_seconds_before_the_hour_belongs_to_the_next_candle(self):
        result = compare(
            [sim_trade(entry_time=datetime(2026, 11, 10, 14, tzinfo=UTC))],
            [live_row(open_time="2026-11-10T13:59:59")],
        )
        self.assertEqual(result["counts"]["uguale"], 1)
        self.assertEqual(result["trades"][0]["entry_hour"], "2026-11-10T14:00:00+00:00")

    def test_entry_in_the_middle_of_the_hour_stays_on_its_candle(self):
        result = compare(
            [sim_trade(entry_time=datetime(2026, 11, 9, 16, tzinfo=UTC))],
            [live_row(open_time="2026-11-09T16:48:00")],
        )
        self.assertEqual(result["counts"]["uguale"], 1)

    def test_different_exit_is_reported(self):
        result = compare([sim_trade(exit_reason="take_profit")], [live_row()])
        self.assertEqual(result["trades"][0]["differences"], ["exit_reason"])


class ActivePeriodsTest(SimCase):

    def run_with(self, entry, periods):
        ScriptedManager.script = {("EURUSD", utc_key(entry)): [signal()]}
        sim = PortfolioSimulator(
            {"EURUSD": make_data([quiet() for _ in range(10)])}, 10_000.0,
            strategy_manager_factory=ScriptedManager, slippage_spread_mult=0.5, active_periods=periods,
        )
        return sim.run(start_time=bar_time(0))

    def at(self, index, minutes=0):
        return server_to_utc(bar_time(index)) + timedelta(minutes=minutes)

    def test_entry_only_after_the_start_of_a_session(self):
        session = [(self.at(3, -12), self.at(6))]
        self.assertEqual(len(self.run_with(3, session).trades), 1)
        self.assertEqual(self.run_with(2, session).trades, [])
        self.assertEqual(self.run_with(6, session).trades, [])

    def test_session_starting_exactly_on_the_bar_cannot_trade_that_bar(self):
        self.assertEqual(self.run_with(3, [(self.at(3), self.at(6))]).trades, [])


class ReplayGuardsTest(unittest.TestCase):

    def test_replay_refuses_walk_forward_and_db(self):
        runner = HistoricalRunner(years=1, start_from=NOW)
        for options in ({"walk_forward": True}, {"save_db": True}, {"exclude_holdout": True}):
            with self.assertRaises(RuntimeError):
                runner.run(**options)

    def test_app_runs_the_replay_module(self):
        process = mock.Mock()
        process.poll.return_value = None
        spawn = mock.Mock(return_value=process)
        with mock.patch("builtins.open", mock.mock_open()):
            BacktestRunner(spawn=spawn, output_path="x.log").start_replay()
        self.assertEqual(spawn.call_args.args[0][1:], ["-m", "backtest.demo_replay"])


if __name__ == "__main__":
    unittest.main()
