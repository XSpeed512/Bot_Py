from datetime import datetime, timezone
import unittest

import pandas as pd

import main
from backtest import portfolio
from utils import server_time

UTC = timezone.utc


def bars(*server_times):
    return pd.DataFrame({"timestamp": pd.to_datetime(list(server_times)), "close": 1.0})


class DecisionTimeTest(unittest.TestCase):

    def test_decision_time_is_the_open_of_the_forming_candle_in_utc(self):
        # Novembre: server = UTC + 2. La candela in formazione apre alle 11 del server
        df = bars("2026-11-13 09:00", "2026-11-13 10:00")
        self.assertEqual(main._decision_time(df), datetime(2026, 11, 13, 8, tzinfo=UTC))

    def test_does_not_depend_on_the_pc_clock(self):
        df = bars("2026-07-06 14:00")
        # Luglio: server = UTC + 3
        self.assertEqual(main._decision_time(df), datetime(2026, 7, 6, 11, tzinfo=UTC))

    def test_same_hour_the_backtest_uses_for_that_bar(self):
        df = bars("2026-11-13 10:00")
        seconds = int(datetime(2026, 11, 13, 10, tzinfo=UTC).timestamp())
        self.assertEqual(main._decision_time(df), portfolio.server_to_utc(seconds))

    def test_no_data_falls_back_to_none(self):
        self.assertIsNone(main._decision_time(None))
        self.assertIsNone(main._decision_time(pd.DataFrame()))

    def test_backtest_and_bot_share_one_conversion(self):
        self.assertIs(portfolio.server_to_utc, server_time.server_to_utc)
        self.assertIs(portfolio.utc_to_server, server_time.utc_to_server)


if __name__ == "__main__":
    unittest.main()
