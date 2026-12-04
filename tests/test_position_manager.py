import unittest
from types import SimpleNamespace
from unittest import mock

import MetaTrader5 as mt5

from risk import position_manager as pm

SYMBOL = SimpleNamespace(
    trade_tick_size=0.00001, point=0.00001, digits=5,
    trade_stops_level=0, trade_freeze_level=0,
)


def position(sl, side=mt5.ORDER_TYPE_BUY, price_open=1.1000, tp=0.0, ticket=1):
    return SimpleNamespace(
        ticket=ticket, symbol="EURUSD", type=side,
        price_open=price_open, sl=sl, tp=tp,
    )


class PositionManagerTest(unittest.TestCase):

    def setUp(self):
        pm._contexts.clear()
        pm._retry_after.clear()
        pm._stop_failures.clear()

    def run_manage(
        self, pos, bid, ask=None, atr=0.0010, initial_sl=1.0950,
        strategy="trend_following", info=SYMBOL, modify_ok=True, trade_lookup=None,
    ):
        ask = bid if ask is None else ask
        if trade_lookup is None:
            trade_lookup = lambda t: {"stop_loss": initial_sl, "strategy": strategy}
        with mock.patch.object(pm, "get_positions", return_value=[pos]), \
             mock.patch.object(pm, "get_price", return_value={"bid": bid, "ask": ask}), \
             mock.patch.object(pm, "modify_sl", return_value=modify_ok) as modify, \
             mock.patch("MetaTrader5.symbol_info", return_value=info), \
             mock.patch("MetaTrader5.history_orders_get", return_value=None):
            pm.manage_positions({"EURUSD": atr}, trade_lookup=trade_lookup)
        return modify

    def assert_sl(self, modify, expected):
        modify.assert_called_once()
        self.assertAlmostEqual(modify.call_args.args[1], expected, places=5)

    def test_no_change_below_breakeven(self):
        self.run_manage(position(1.0950), bid=1.1040).assert_not_called()

    def test_breakeven_at_one_r(self):
        self.assert_sl(self.run_manage(position(1.0950), bid=1.1051), 1.1000)

    def test_regression_trailing_still_works_after_breakeven(self):
        # Con pos.sl == price_open il vecchio codice calcolava rischio zero e usciva
        modify = self.run_manage(position(1.1000), bid=1.1101)
        self.assert_sl(modify, 1.1091)

    def test_r_stays_anchored_to_initial_stop_after_trailing(self):
        # SL già a +0.0080: col vecchio 1R (0.0080) 1.1120 sarebbe 1.5R, sotto la soglia di 2R.
        # Col rischio iniziale reale (0.0050) è 2.4R, quindi il trailing è attivo.
        modify = self.run_manage(position(1.1080), bid=1.1120)
        self.assert_sl(modify, 1.1110)

    def test_trailing_never_moves_stop_backward(self):
        self.run_manage(position(1.1095), bid=1.1101).assert_not_called()

    def test_short_breakeven_and_trailing(self):
        short = mt5.ORDER_TYPE_SELL
        self.assert_sl(
            self.run_manage(position(1.1050, side=short), bid=1.0948, ask=1.0949, initial_sl=1.1050),
            1.1000,
        )
        pm._contexts.clear()
        self.assert_sl(
            self.run_manage(position(1.1000, side=short), bid=1.0898, ask=1.0899, initial_sl=1.1050),
            1.0909,
        )

    def test_breakeven_does_not_need_atr(self):
        self.assert_sl(self.run_manage(position(1.0950), bid=1.1051, atr=0.0), 1.1000)

    def test_trailing_needs_valid_atr(self):
        self.run_manage(position(1.1000), bid=1.1101, atr=0.0).assert_not_called()

    def test_small_trailing_moves_are_skipped(self):
        # Il trailing porterebbe lo SL a 1.10911: 1 punto, sotto 0.05 ATR
        self.run_manage(position(1.1091), bid=1.11011).assert_not_called()

    def test_stops_level_clamps_new_stop(self):
        info = SimpleNamespace(**{**vars(SYMBOL), "trade_stops_level": 600})
        modify = self.run_manage(position(1.0950), bid=1.1051, info=info)
        self.assert_sl(modify, 1.0991)

    def test_freeze_level_blocks_modification(self):
        info = SimpleNamespace(**{**vars(SYMBOL), "trade_freeze_level": 100})
        modify = self.run_manage(position(1.1000, tp=1.1105), bid=1.1101, info=info)
        modify.assert_not_called()

    def test_rejected_modification_backs_off(self):
        pos = position(1.0950)
        self.run_manage(pos, bid=1.1051, modify_ok=False).assert_called_once()
        self.run_manage(pos, bid=1.1051).assert_not_called()

    def test_initial_stop_recovered_from_history_after_restart(self):
        order = SimpleNamespace(time_setup_msc=1, ticket=1, sl=1.0950)
        with mock.patch.object(pm, "get_positions", return_value=[position(1.1000)]), \
             mock.patch.object(pm, "get_price", return_value={"bid": 1.1101, "ask": 1.1101}), \
             mock.patch.object(pm, "modify_sl", return_value=True) as modify, \
             mock.patch("MetaTrader5.symbol_info", return_value=SYMBOL), \
             mock.patch("MetaTrader5.history_orders_get", return_value=[order]):
            pm.manage_positions({"EURUSD": 0.0010}, trade_lookup=lambda t: None)
        self.assert_sl(modify, 1.1091)

    def test_unknown_initial_stop_is_not_managed(self):
        modify = self.run_manage(position(1.1000), bid=1.1101, trade_lookup=lambda t: None)
        modify.assert_not_called()

    def test_context_is_immutable_and_released_on_close(self):
        pos = position(1.0950)
        self.run_manage(pos, bid=1.1040)
        # Un DB che cambia non altera il 1R di un trade già in gestione
        self.run_manage(pos, bid=1.1040, initial_sl=1.0990).assert_not_called()
        self.assertEqual(pm._contexts[1].initial_sl, 1.0950)

        with mock.patch.object(pm, "get_positions", return_value=[]):
            pm.manage_positions({})
        self.assertNotIn(1, pm._contexts)

    def test_missing_stop_is_restored_from_initial_stop(self):
        with mock.patch.object(pm, "emergency_close") as close:
            modify = self.run_manage(position(0.0), bid=1.1010)
        self.assert_sl(modify, 1.0950)
        close.assert_not_called()

    def test_missing_stop_is_closed_after_repeated_refusals(self):
        pm._contexts.clear()
        pos = position(0.0)
        with mock.patch.object(pm, "emergency_close") as close:
            for _ in range(pm.config.PROTECTION_ATTEMPTS):
                pm._retry_after.clear()
                self.run_manage(pos, bid=1.1010, modify_ok=False)
        close.assert_called_once_with(1, "stop_loss_restore_failed")

    def test_missing_stop_with_price_beyond_it_is_closed(self):
        with mock.patch.object(pm, "emergency_close") as close:
            modify = self.run_manage(position(0.0), bid=1.0940)
        modify.assert_not_called()
        close.assert_called_once_with(1, "no_stop_loss_and_price_beyond_initial_stop")

    def test_missing_stop_with_unknown_initial_stop_is_closed(self):
        with mock.patch.object(pm, "emergency_close") as close:
            self.run_manage(position(0.0), bid=1.1010, trade_lookup=lambda t: None)
        close.assert_called_once_with(1, "no_stop_loss_and_initial_stop_unknown")

    def test_parameters_follow_the_strategy(self):
        # 1.2R: oltre il trailing di mean_reversion, sotto quello di trend_following
        modify = self.run_manage(position(1.0950), bid=1.1061, strategy="mean_reversion")
        self.assert_sl(modify, 1.1055)


if __name__ == "__main__":
    unittest.main()
