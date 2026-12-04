from datetime import datetime, timezone
import unittest
from unittest import mock

import config
from backtest.portfolio import PortfolioSimulator, bot_is_on
from tests.test_backtest import ScriptedManager, SimCase, bar_time, make_data, quiet, signal, utc_key

ROME_8_20 = {"timezone": "Europe/Rome", "start_hour": 8, "end_hour": 20, "weekdays": (0, 1, 2, 3, 4)}


def server(year, month, day, hour):
    return int(datetime(year, month, day, hour, tzinfo=timezone.utc).timestamp())


class BotIsOnTest(unittest.TestCase):

    def test_always_on_without_a_schedule(self):
        self.assertTrue(bot_is_on(server(2026, 1, 10, 3), None))

    def test_winter_hours(self):
        # Lunedì d'inverno: server = Roma + 1
        self.assertFalse(bot_is_on(server(2026, 1, 12, 8), ROME_8_20))
        self.assertTrue(bot_is_on(server(2026, 1, 12, 9), ROME_8_20))
        self.assertTrue(bot_is_on(server(2026, 1, 12, 20), ROME_8_20))
        self.assertFalse(bot_is_on(server(2026, 1, 12, 21), ROME_8_20))

    def test_weeks_when_us_and_europe_change_clock_on_different_dates(self):
        # A metà marzo New York è già all'ora legale e Roma no: server = Roma + 2
        self.assertFalse(bot_is_on(server(2026, 3, 16, 9), ROME_8_20))
        self.assertTrue(bot_is_on(server(2026, 3, 16, 10), ROME_8_20))

    def test_weekend_is_off(self):
        self.assertFalse(bot_is_on(server(2026, 1, 10, 12), ROME_8_20))
        self.assertFalse(bot_is_on(server(2026, 1, 11, 12), ROME_8_20))


class SimulationWithHoursTest(SimCase):

    N_BARS = 72

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(config, "BT_OPERATING_HOURS", ROME_8_20)
        patcher.start()
        self.addCleanup(patcher.stop)
        on = [bot_is_on(bar_time(i), ROME_8_20) for i in range(self.N_BARS)]
        # Prima ora di una giornata, dopo almeno una barra a bot spento
        self.first_on = next(i for i in range(1, self.N_BARS) if on[i] and not on[i - 1])
        self.last_on = next(i for i in range(self.first_on, self.N_BARS) if not on[i + 1])

    def run_sim(self, entry, bars=None):
        ScriptedManager.script = {("EURUSD", utc_key(entry)): [signal()]}
        rows = [quiet() for _ in range(self.N_BARS)]
        for index, bar in (bars or {}).items():
            rows[index] = bar
        sim = PortfolioSimulator(
            {"EURUSD": make_data(rows)}, 10_000.0,
            strategy_manager_factory=ScriptedManager, slippage_spread_mult=0.5,
        )
        return sim.run(start_time=bar_time(0))

    def test_no_entry_while_off(self):
        self.assertEqual(self.run_sim(self.first_on - 1).trades, [])

    def test_no_entry_in_the_first_hour_after_start(self):
        self.assertEqual(self.run_sim(self.first_on).trades, [])

    def test_entry_from_the_second_hour(self):
        self.assertEqual(len(self.run_sim(self.first_on + 1).trades), 1)

    def test_stop_on_the_broker_fires_while_off(self):
        night = self.last_on + 2
        crash = (1.1000, 1.1002, 1.0900, 1.0920)
        result = self.run_sim(self.last_on, {night: crash})
        self.assertEqual(result.trades[0].exit_reason, "stop_loss")
        self.assertEqual(int(result.trades[0].exit_time.timestamp()), utc_key(night))

    def test_stop_is_not_moved_while_off(self):
        with mock.patch("backtest.portfolio.compute_sl_move", return_value=None) as move:
            self.run_sim(self.last_on, {self.last_on + 1: quiet()})
        on_bars = sum(bot_is_on(bar_time(i), ROME_8_20) for i in range(self.last_on, self.N_BARS))
        self.assertEqual(move.call_count, on_bars)


if __name__ == "__main__":
    unittest.main()
