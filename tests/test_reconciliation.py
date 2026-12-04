import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

import MetaTrader5 as mt5

import config
from ai.learning_module import LearningModule
from execution import reconciliation as rc
from execution.broker_connector import PositionSummary
from risk.risk_manager import RiskManager

SERVER_OFFSET = 2 * 3600
OPENED_AT = datetime(2026, 11, 3, 10, 0, 0, tzinfo=timezone.utc)
OPENED_SERVER = int(OPENED_AT.timestamp()) + SERVER_OFFSET


def summary(
    ticket=500, net_parts=(50.0, -1.0, -2.0, -0.5), entry_volume=0.10, closed_volume=0.10,
    entry=1.1000, exit_price=1.1050, close_reason=mt5.DEAL_REASON_TP, close_after=3600,
):
    gross, commission, swap, fee = net_parts
    return PositionSummary(
        position_id=ticket, symbol="EURUSD", entry_volume=entry_volume,
        closed_volume=closed_volume, avg_entry_price=entry, avg_exit_price=exit_price,
        gross_profit=gross, commission=commission, swap=swap, fee=fee,
        open_time=OPENED_SERVER, close_time=OPENED_SERVER + close_after,
        close_reason=close_reason,
    )


def live_position(ticket=500, volume=0.10, sl=1.0950):
    return SimpleNamespace(
        ticket=ticket, symbol="EURUSD", type=mt5.ORDER_TYPE_BUY, volume=volume,
        price_open=1.1000, sl=sl, tp=1.1100, time=OPENED_SERVER, magic=config.MAGIC_NUMBER,
    )


class ReconciliationTestCase(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = os.path.join(tmp.name, "trades.db")
        patcher = mock.patch.object(config, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)

        rc._pending_logged_at.clear()
        self.learning = LearningModule()
        self.tracker = mock.Mock(current_balance=0.0)
        self.risk = RiskManager()
        self.positions = []
        self.summaries = {}

        for target, kwargs in (
            ("fetch_positions", {"side_effect": lambda: self.positions}),
            ("summarize_position", {"side_effect": lambda t: self.summaries.get(t)}),
            ("estimate_server_offset", {"return_value": SERVER_OFFSET}),
            ("monetary_risk", {"return_value": 50.0}),
        ):
            patcher = mock.patch.object(rc, target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

        patcher = mock.patch("MetaTrader5.history_orders_get", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def open_row(self, ticket=500, direction="BUY", sl=1.0950, risk_amount=50.0, strategy="breakout"):
        self.learning.record_trade_open(
            symbol="EURUSD", direction=direction, entry_price=1.1000, sl=sl, tp=1.1100,
            volume=0.10, ticket=ticket, strategy=strategy, risk_amount=risk_amount,
            open_time=OPENED_AT.replace(tzinfo=None).isoformat(timespec="seconds"),
        )

    def row(self, ticket=500):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            found = conn.execute("SELECT * FROM trades WHERE ticket = ?", (ticket,)).fetchone()
            return dict(found) if found else None
        finally:
            conn.close()

    def reconcile(self, balance=5000.0):
        return rc.reconcile_trades(self.learning, self.tracker, self.risk, balance)


class ClosureTest(ReconciliationTestCase):

    def test_closed_trade_records_net_result_and_costs(self):
        self.open_row()
        self.summaries[500] = summary()
        self.assertEqual(self.reconcile()["reconciled"], 1)

        row = self.row()
        self.assertEqual(row["result"], "WIN")
        self.assertAlmostEqual(row["pnl"], 46.5)
        self.assertEqual(row["gross_pnl"], 50.0)
        self.assertEqual(row["commission"], -1.0)
        self.assertEqual(row["swap"], -2.0)
        self.assertEqual(row["fee"], -0.5)
        self.assertEqual(row["exit_price"], 1.1050)
        self.assertEqual(row["closed_volume"], 0.10)
        self.assertEqual(row["exit_reason"], "take_profit")

    def test_costs_can_turn_a_gross_win_into_a_loss(self):
        self.open_row()
        self.summaries[500] = summary(net_parts=(1.0, -0.5, -1.0, 0.0))
        self.reconcile()
        self.assertEqual(self.row()["result"], "LOSS")
        self.assertEqual(self.risk.account.consecutive_losses, 1)
        self.assertFalse(self.tracker.record_trade.call_args.args[0].was_winner)

    def test_r_multiple_uses_monetary_risk(self):
        self.open_row(risk_amount=25.0)
        self.summaries[500] = summary()
        self.reconcile()
        self.assertAlmostEqual(self.row()["risk_reward"], 46.5 / 25.0)
        record = self.tracker.record_trade.call_args.args[0]
        self.assertAlmostEqual(record.r_multiple, round(46.5 / 25.0, 3))

    def test_missing_risk_amount_is_recomputed_from_initial_stop(self):
        self.open_row(risk_amount=None)
        self.summaries[500] = summary()
        self.reconcile()
        rc.monetary_risk.assert_called_with("EURUSD", True, 0.10, 1.1000, 1.0950)
        self.assertAlmostEqual(self.row()["risk_reward"], 46.5 / 50.0)

    def test_close_time_is_converted_to_utc(self):
        self.open_row()
        self.summaries[500] = summary(close_after=3600)
        self.reconcile()
        self.assertEqual(self.row()["close_time"], "2026-11-03T11:00:00+00:00")

    def test_offset_comes_from_the_trade_when_ticks_are_stale(self):
        # A mercato chiuso il tick non aiuta, il trade sì
        self.open_row()
        self.summaries[500] = summary(close_after=3600)
        with mock.patch.object(rc, "estimate_server_offset", return_value=None):
            self.reconcile()
        self.assertEqual(self.row()["close_time"], "2026-11-03T11:00:00+00:00")

    def test_real_entry_and_volume_replace_recorded_ones(self):
        self.open_row()
        self.summaries[500] = summary(entry=1.1003, entry_volume=0.08, closed_volume=0.08)
        self.reconcile()
        row = self.row()
        self.assertEqual(row["entry"], 1.1003)
        self.assertEqual(row["lot_size"], 0.08)
        self.assertEqual(row["stop_loss"], 1.0950)

    def test_closure_is_applied_only_once(self):
        self.open_row()
        self.summaries[500] = summary(net_parts=(-50.0, 0.0, 0.0, 0.0))
        self.assertEqual(self.reconcile()["reconciled"], 1)
        self.assertEqual(self.reconcile()["reconciled"], 0)
        self.assertEqual(self.tracker.record_trade.call_count, 1)
        self.assertEqual(self.risk.account.consecutive_losses, 1)

    def test_offline_closures_update_loss_counter_in_closing_order(self):
        self.open_row(ticket=1)
        self.open_row(ticket=2)
        self.summaries[1] = summary(ticket=1, net_parts=(10.0, 0, 0, 0), close_after=7200)
        self.summaries[2] = summary(ticket=2, net_parts=(-10.0, 0, 0, 0), close_after=3600)
        self.reconcile()
        # La vincita è l'ultima in ordine di chiusura e azzera il contatore
        self.assertEqual(self.risk.account.consecutive_losses, 0)
        self.assertEqual(self.risk.account.consecutive_wins, 1)
        pnls = [c.args[0].pnl for c in self.tracker.record_trade.call_args_list]
        self.assertEqual(pnls, [-10.0, 10.0])

    def test_tracker_error_does_not_block_risk_update(self):
        self.tracker.record_trade.side_effect = RuntimeError("boom")
        self.open_row()
        self.summaries[500] = summary(net_parts=(-5.0, 0, 0, 0))
        self.assertEqual(self.reconcile()["reconciled"], 1)
        self.assertEqual(self.risk.account.consecutive_losses, 1)

    def test_pnl_pct_is_on_capital_before_the_trade(self):
        self.open_row()
        self.summaries[500] = summary(net_parts=(100.0, 0, 0, 0))
        self.reconcile(balance=5100.0)
        record, balance = self.tracker.record_trade.call_args.args
        self.assertAlmostEqual(record.pnl_pct, 100.0 / 5000.0)
        self.assertEqual(balance, 5100.0)


class SafetyTest(ReconciliationTestCase):

    def test_unavailable_mt5_changes_nothing(self):
        self.open_row()
        self.summaries[500] = summary()
        with mock.patch.object(rc, "fetch_positions", side_effect=None, return_value=None):
            report = self.reconcile()
        self.assertFalse(report["available"])
        self.assertEqual(self.row()["result"], "OPEN")

    def test_position_still_open_is_left_alone(self):
        self.open_row()
        self.positions = [live_position()]
        self.summaries[500] = summary()
        report = self.reconcile()
        self.assertEqual(report["still_open"], 1)
        self.assertEqual(self.row()["result"], "OPEN")

    def test_missing_history_is_retried_until_it_appears(self):
        self.open_row()
        self.assertEqual(self.reconcile()["pending"], 1)
        self.assertEqual(self.row()["result"], "OPEN")
        self.assertEqual(self.reconcile()["pending"], 1)

        self.summaries[500] = summary()
        self.assertEqual(self.reconcile()["reconciled"], 1)
        self.assertEqual(self.row()["result"], "WIN")

    def test_incomplete_history_stays_open(self):
        self.open_row()
        self.summaries[500] = summary(closed_volume=0.04)
        self.assertEqual(self.reconcile()["pending"], 1)
        self.assertEqual(self.row()["result"], "OPEN")

    def test_partial_close_is_recorded_and_final_result_aggregates(self):
        self.open_row()
        self.positions = [live_position(volume=0.06)]
        self.reconcile()
        row = self.row()
        self.assertEqual(row["result"], "OPEN")
        self.assertAlmostEqual(row["closed_volume"], 0.04)

        self.positions = []
        self.summaries[500] = summary()
        self.reconcile()
        row = self.row()
        self.assertEqual(row["result"], "WIN")
        self.assertEqual(row["closed_volume"], 0.10)
        self.assertEqual(row["lot_size"], 0.10)


class AdoptionTest(ReconciliationTestCase):

    def test_untracked_position_is_adopted_once(self):
        self.positions = [live_position()]
        self.assertEqual(self.reconcile()["adopted"], 1)
        self.assertEqual(self.reconcile()["adopted"], 0)

        row = self.row()
        self.assertEqual(row["result"], "OPEN")
        self.assertEqual(row["strategy"], "unknown")
        self.assertEqual(row["entry"], 1.1000)
        self.assertEqual(row["risk_amount"], 50.0)
        self.assertEqual(row["open_time"], "2026-11-03T10:00:00+00:00")

    def test_adopted_position_uses_stop_of_opening_order(self):
        # Lo SL corrente può essere già stato spostato
        order = SimpleNamespace(time_setup_msc=1, ticket=1, sl=1.0950)
        self.positions = [live_position(sl=1.1000)]
        with mock.patch("MetaTrader5.history_orders_get", return_value=[order]):
            self.reconcile()
        self.assertEqual(self.row()["stop_loss"], 1.0950)

    def test_adopted_position_closes_normally(self):
        self.positions = [live_position()]
        self.reconcile()
        self.positions = []
        self.summaries[500] = summary()
        self.assertEqual(self.reconcile()["reconciled"], 1)
        self.assertEqual(self.row()["result"], "WIN")

    def test_database_error_does_not_create_duplicates(self):
        self.positions = [live_position()]
        with mock.patch.object(self.learning, "has_trade", return_value=True):
            self.assertEqual(self.reconcile()["adopted"], 0)
        self.assertIsNone(self.row())


class ExitReasonTest(unittest.TestCase):

    TRADE = {"stop_loss": 1.0950, "direction": "BUY"}

    def reason(self, close_reason, exit_price=1.0950, trade=None):
        return rc.determine_exit_reason(
            trade or self.TRADE,
            summary(close_reason=close_reason, exit_price=exit_price),
        )

    def test_take_profit(self):
        self.assertEqual(self.reason(mt5.DEAL_REASON_TP, 1.1100), "take_profit")

    def test_stop_at_initial_level(self):
        self.assertEqual(self.reason(mt5.DEAL_REASON_SL), "stop_loss")

    def test_stop_with_slippage_is_still_initial_stop(self):
        self.assertEqual(self.reason(mt5.DEAL_REASON_SL, 1.0948), "stop_loss")

    def test_stop_at_breakeven_is_a_moved_stop(self):
        # Il vecchio confronto sui prezzi le etichettava "manual"
        self.assertEqual(self.reason(mt5.DEAL_REASON_SL, 1.1000), "trailing_stop")

    def test_short_moved_stop(self):
        trade = {"stop_loss": 1.1050, "direction": "SELL"}
        self.assertEqual(self.reason(mt5.DEAL_REASON_SL, 1.1000, trade), "trailing_stop")
        self.assertEqual(self.reason(mt5.DEAL_REASON_SL, 1.1050, trade), "stop_loss")

    def test_other_reasons(self):
        self.assertEqual(self.reason(mt5.DEAL_REASON_CLIENT), "manual")
        self.assertEqual(self.reason(mt5.DEAL_REASON_MOBILE), "manual")
        self.assertEqual(self.reason(mt5.DEAL_REASON_EXPERT), "bot_close")
        self.assertEqual(self.reason(mt5.DEAL_REASON_SO), "stop_out")
        self.assertEqual(self.reason(None), "other")


if __name__ == "__main__":
    unittest.main()
