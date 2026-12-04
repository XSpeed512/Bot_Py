import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import config
import main
from risk import risk_manager as rm_module
from risk.risk_manager import RiskManager

# Mercoledì, così giorno e settimana cambiano in modo indipendente
WEDNESDAY = datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class RiskLimitsTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "state", "risk_state.json")
        self.clock = Clock(WEDNESDAY)
        patcher = mock.patch.object(rm_module, "_utc_now", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def manager(self, equity=10_000.0, login=1):
        rm = RiskManager(state_path=self.path)
        rm.update_account(10_000.0, equity=equity, login=login)
        return rm

    def test_no_block_on_healthy_account(self):
        self.assertIsNone(self.manager().entry_block_reason())

    def test_daily_limit_counts_floating_losses(self):
        rm = self.manager()
        rm.update_account(10_000.0, equity=9_690.0)  # balance intatto, equity -3.1%
        self.assertEqual(rm.entry_block_reason(), "daily_loss_limit")

    def test_daily_limit_stays_latched_after_recovery_and_clears_next_day(self):
        rm = self.manager()
        rm.update_account(10_000.0, equity=9_690.0)
        rm.entry_block_reason()
        rm.update_account(10_000.0, equity=9_950.0)
        self.assertEqual(rm.entry_block_reason(), "daily_loss_limit")

        self.clock.now += timedelta(days=1)
        rm.update_account(10_000.0, equity=9_950.0)
        self.assertIsNone(rm.entry_block_reason())

    def test_daily_reference_survives_restart_on_same_day(self):
        self.manager()
        rm = self.manager(equity=9_690.0)  # riavvio dopo la perdita
        self.assertEqual(rm.entry_block_reason(), "daily_loss_limit")

    def test_weekly_limit_uses_start_of_week_not_peak(self):
        # -6% dal picco ma sopra il riferimento di inizio settimana: il vecchio
        # codice, che misurava dal picco, lo avrebbe bloccato.
        rm = self.manager()
        rm.update_account(11_000.0, equity=11_000.0)
        rm.update_account(10_340.0, equity=10_340.0)
        self.assertIsNone(rm.entry_block_reason())

    def test_weekly_limit_latches_until_next_week(self):
        rm = self.manager()
        for equity in (9_800.0, 9_550.0):  # giovedì e venerdì, sotto il limite giornaliero
            self.clock.now += timedelta(days=1)
            rm.update_account(10_000.0, equity=equity)
            self.assertIsNone(rm.entry_block_reason())
        self.assertEqual(rm.account.week_id, "2026-W45")

        rm.update_account(10_000.0, equity=9_490.0)
        self.assertEqual(rm.entry_block_reason(), "weekly_loss_limit")

        rm.update_account(10_000.0, equity=9_900.0)
        self.assertEqual(rm.entry_block_reason(), "weekly_loss_limit")

        self.clock.now += timedelta(days=3)  # lunedì
        rm.update_account(10_000.0, equity=9_900.0)
        self.assertIsNone(rm.entry_block_reason())

    def test_drawdown_halt_requires_manual_reset_across_restarts(self):
        rm = self.manager()
        rm.update_account(10_000.0, equity=9_100.0)
        self.assertIn("halt_drawdown", rm.entry_block_reason())

        self.clock.now += timedelta(days=14)
        rm = self.manager(equity=10_500.0)
        self.assertIn("halt_drawdown", rm.entry_block_reason())

        rm.reset_halt()
        rm = self.manager(equity=10_400.0)
        self.assertIsNone(rm.entry_block_reason())
        self.assertEqual(rm.account.peak_equity, 10_400.0)

    def test_consecutive_loss_pause_survives_restart_and_expires(self):
        rm = self.manager()
        for _ in range(config.RUIN_MAX_CONSEC_LOSSES):
            rm.update_after_trade(was_winner=False)
        self.assertEqual(rm.entry_block_reason(), "consecutive_losses_pause")

        rm = self.manager()
        self.assertEqual(rm.entry_block_reason(), "consecutive_losses_pause")

        self.clock.now += timedelta(hours=config.RUIN_PAUSE_HOURS, seconds=1)
        self.assertIsNone(rm.entry_block_reason())
        # Regressione: il contatore fermo al massimo riattivava la pausa all'infinito
        self.assertIsNone(rm.entry_block_reason())

    def test_consecutive_counter_survives_restart(self):
        rm = self.manager()
        rm.update_after_trade(was_winner=False)
        rm.update_after_trade(was_winner=False)
        self.assertEqual(self.manager().account.consecutive_losses, 2)

    def test_corrupt_state_blocks_entries_and_keeps_a_copy(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("{ non json")

        rm = self.manager()
        self.assertEqual(rm.entry_block_reason(), "halt_state_file_corrupt")
        self.assertTrue(os.path.exists(self.path + ".corrupt"))

        rm.reset_halt()
        self.assertIsNone(self.manager().entry_block_reason())

    def test_incomplete_state_blocks_entries(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"peak_equity": 1.0}, fh)
        self.assertEqual(self.manager().entry_block_reason(), "halt_state_file_corrupt")

    def test_different_account_does_not_inherit_state(self):
        rm = self.manager()
        rm.update_account(10_000.0, equity=9_100.0)
        rm.entry_block_reason()
        other = self.manager(login=2)
        self.assertIsNone(other.entry_block_reason())

    def test_without_state_path_nothing_is_written(self):
        rm = RiskManager()
        rm.update_account(10_000.0)
        rm.update_after_trade(was_winner=False)
        self.assertFalse(os.path.exists(self.path))


class SyncRiskStateTest(unittest.TestCase):

    def sync(self, snapshot, positions=()):
        rm = RiskManager()
        rm.update_account(10_000.0, equity=10_000.0)
        market_data = SimpleNamespace(get_account_snapshot=lambda: snapshot)
        with mock.patch("MetaTrader5.positions_get", return_value=positions):
            return main._sync_risk_state(market_data, rm), rm

    def test_healthy_account_is_not_blocked(self):
        snapshot = {"balance": 10_000.0, "equity": 10_000.0, "login": 1}
        self.assertIsNone(self.sync(snapshot)[0])

    def test_equity_loss_blocks_entries(self):
        snapshot = {"balance": 10_000.0, "equity": 9_600.0, "login": 1}
        self.assertEqual(self.sync(snapshot)[0], "daily_loss_limit")

    def test_unavailable_account_blocks_cycle_without_latching(self):
        reason, rm = self.sync(None)
        self.assertEqual(reason, "account_unavailable")
        self.assertFalse(rm.account.daily_limit_hit)
        self.assertIsNone(rm.account.halt_reason)

    def test_unavailable_positions_block_cycle(self):
        snapshot = {"balance": 10_000.0, "equity": 10_000.0, "login": 1}
        self.assertEqual(self.sync(snapshot, positions=None)[0], "positions_unavailable")


if __name__ == "__main__":
    unittest.main()
