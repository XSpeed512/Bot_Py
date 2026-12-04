import copy
from datetime import datetime, timedelta, timezone
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

import config
from ai import learning_module
from ai.learning_module import LearningModule
from self_improve.adaptation import (
    MODE_ACTIVE,
    MODE_OFF,
    MODE_SHADOW,
    VERDICT_BETTER,
    VERDICT_INSUFFICIENT,
    VERDICT_NOT_BETTER,
    AdaptationManager,
    compare_shadow,
)
from self_improve.tracker import PerformanceTracker, TradeRecord
from strategy.strategy_manager import StrategyManager

START = datetime(2026, 6, 1, tzinfo=timezone.utc)
NAME = "trend_following"


def record(r=1.0, reason="take_profit", strategy=NAME, when=None, regime="trending_bull"):
    moment = (when or START).isoformat()
    return TradeRecord(
        trade_id="x", symbol="EURUSD", direction="BUY", regime=regime,
        entry_price=1.1, exit_price=1.1, position_size=0.1, stop_loss=1.09, take_profit=1.12,
        pnl=r * 10, pnl_pct=0.0, r_multiple=r, duration_bars=1,
        entry_time=moment, exit_time=moment, confidence=70.0, trade_quality=70.0,
        risk_score=20.0, strategy=strategy, was_winner=r > 0, exit_reason=reason,
    )


class TempState(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="final_bot_adapt_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for name, value in (
            ("PERF_TRACK_FILE", os.path.join(self.tmp, "performance_{dataset}.json")),
            ("SELF_IMPROVE_STATE_FILE", os.path.join(self.tmp, "adaptation_{dataset}.json")),
            ("SELF_IMPROVE_LOG_FILE", os.path.join(self.tmp, "log_{dataset}.jsonl")),
        ):
            patcher = mock.patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tracker(self, dataset="demo"):
        return PerformanceTracker(config.build_strategy_config(config.STRAT_TREND), dataset=dataset)

    def log_events(self, dataset="demo"):
        path = config.SELF_IMPROVE_LOG_FILE.format(dataset=dataset)
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]


class DatasetSeparationTest(TempState):

    def test_each_dataset_has_its_own_file(self):
        demo = self.tracker("demo")
        demo.record_trade(record(), 1000.0)
        self.assertTrue(os.path.exists(config.PERF_TRACK_FILE.format(dataset="demo")))
        self.assertEqual(len(self.tracker("demo").trades), 1)
        self.assertEqual(self.tracker("live").trades, [])

    def test_trade_is_labelled_with_its_dataset(self):
        tracker = self.tracker("live")
        tracker.record_trade(record(), 1000.0)
        self.assertEqual(tracker.trades[0].dataset, "live")

    def test_file_of_another_dataset_is_refused(self):
        with open(config.PERF_TRACK_FILE.format(dataset="demo"), "w", encoding="utf-8") as fh:
            json.dump({"dataset": "backtest", "trades": [], "current_balance": 123.0}, fh)
        self.assertEqual(self.tracker("demo").current_balance, 0.0)

    def test_new_tracker_starts_empty_without_old_backtest_multiplier(self):
        self.assertEqual(self.tracker().setup_confidence_multiplier("trending_bear", "sell", NAME), 1.0)

    def test_wrong_strategy_name_is_merged_into_the_right_one(self):
        tracker = self.tracker()
        tracker.record_trade(record(strategy="tred_following"), 1000.0)
        self.assertEqual(tracker.trades[0].strategy, NAME)
        self.assertEqual(len(tracker.strategy_trades(NAME)), 1)

    def test_canonical_names(self):
        self.assertEqual(config.canonical_strategy_name("Tred_Following "), NAME)
        self.assertEqual(config.canonical_strategy_name("breakout"), "breakout")
        self.assertEqual(config.canonical_strategy_name("inventata"), "unknown")
        self.assertEqual(config.canonical_strategy_name(None), "unknown")


class DatabaseTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="final_bot_db_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        patcher = mock.patch.object(config, "DB_PATH", os.path.join(self.tmp, "trades.db"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def old_database(self):
        conn = sqlite3.connect(config.DB_PATH)
        conn.execute("""
            CREATE TABLE trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, direction TEXT NOT NULL,
                entry REAL NOT NULL, stop_loss REAL NOT NULL, take_profit REAL NOT NULL,
                lot_size REAL NOT NULL, result TEXT NOT NULL DEFAULT 'OPEN', pnl REAL, risk_reward REAL,
                open_time TEXT NOT NULL, close_time TEXT, ticket INTEGER, notes TEXT,
                strategy TEXT DEFAULT "tred_following", source TEXT NOT NULL DEFAULT 'trading'
            )
        """)
        for strategy, source in (("tred_following", "trading"), ("breakout", "backtest"), ("trend_following", "trading")):
            conn.execute(
                "INSERT INTO trades (symbol, direction, entry, stop_loss, take_profit, lot_size, "
                "result, pnl, open_time, strategy, source) VALUES ('X','BUY',1,1,1,1,'WIN',1,'t',?,?)",
                (strategy, source),
            )
        conn.commit()
        conn.close()

    def rows(self):
        conn = sqlite3.connect(config.DB_PATH)
        result = conn.execute("SELECT strategy, source, dataset FROM trades ORDER BY id").fetchall()
        conn.close()
        return result

    def test_migration_labels_old_rows_and_fixes_the_name(self):
        self.old_database()
        LearningModule()
        self.assertEqual(self.rows(), [
            (NAME, "trading", "demo_legacy"),
            ("breakout", "backtest", "backtest"),
            (NAME, "trading", "demo_legacy"),
        ])

    def test_migration_does_not_touch_new_rows_when_run_again(self):
        self.old_database()
        LearningModule("demo").record_trade_open(
            symbol="X", direction="BUY", entry_price=1.0, sl=0.9, tp=1.2, volume=0.1, ticket=7,
            strategy=NAME,
        )
        LearningModule("demo")
        self.assertEqual(self.rows()[-1][2], "demo")

    def test_new_trades_cannot_use_an_unregistered_name(self):
        module = LearningModule("demo")
        module.record_trade_open(
            symbol="X", direction="BUY", entry_price=1.0, sl=0.9, tp=1.2, volume=0.1, ticket=7,
            strategy="tred_following",
        )
        module.record_trade_open(
            symbol="X", direction="BUY", entry_price=1.0, sl=0.9, tp=1.2, volume=0.1, ticket=8,
            strategy="inventata",
        )
        self.assertEqual([r[0] for r in self.rows()], [NAME, "unknown"])

    def test_statistics_can_be_limited_to_one_dataset(self):
        self.old_database()
        LearningModule()
        self.assertEqual(len(learning_module.load_trades(dataset="backtest")), 1)
        self.assertEqual(len(learning_module.load_trades(dataset="demo_legacy")), 2)
        self.assertEqual(learning_module.get_performance_stats(dataset="backtest")["total_trades"], 1)


class ProposalTest(TempState):

    def proposal(self, trades, block=None):
        tracker = self.tracker()
        for trade in trades:
            tracker.record_trade(trade, 1000.0)
        return tracker.propose_parameters(block or config.STRAT_TREND, NAME)

    def test_losing_results_raise_the_threshold_instead_of_lowering_it(self):
        result = self.proposal([record(-1.0, "stop_loss")] * 10 + [record(1.0)] * 5)
        self.assertGreater(result["params"]["min_confidence"], config.STRAT_TREND["min_confidence"])

    def test_change_is_limited_per_cycle_and_inside_bounds(self):
        block = {**config.STRAT_TREND, "min_confidence": 81.0}
        result = self.proposal([record(-1.0, "stop_loss")] * 20, block)
        self.assertEqual(result["params"]["min_confidence"], config.SELF_IMPROVE_BOUNDS["min_confidence"][1])

        result = self.proposal([record(-1.0, "stop_loss")] * 20)
        step = result["params"]["sl_atr_multiplier"] - config.STRAT_TREND["sl_atr_multiplier"]
        self.assertLessEqual(step, config.STRAT_TREND["sl_atr_multiplier"] * config.SELF_IMPROVE_ADAPTATION_RATE + 1e-9)

    def test_real_exit_reasons_are_used(self):
        result = self.proposal([record(-1.0, "stop_loss")] * 20)
        self.assertIn("sl_atr_multiplier", result["params"])
        self.assertEqual(result["stats"]["stop_share"], 1.0)

    def test_proposal_does_not_touch_its_input(self):
        before = copy.deepcopy(config.STRAT_TREND)
        self.proposal([record(-1.0, "stop_loss")] * 20)
        self.assertEqual(config.STRAT_TREND, before)

    def test_every_change_has_a_reason(self):
        result = self.proposal([record(-1.0, "stop_loss")] * 20)
        self.assertEqual(set(result["params"]), set(result["reasons"]))

    def test_no_change_when_nothing_is_wrong(self):
        trades = [record(0.1, "trailing_stop")] * 7 + [record(0.1, "take_profit")] * 3
        self.assertEqual(self.proposal(trades)["params"], {})

    def test_target_from_strategy_is_not_tuned(self):
        result = self.proposal([record(0.1, "trailing_stop")] * 10, config.STRAT_MEAN_REV)
        self.assertNotIn("tp_atr_multiplier", result["params"])

    def test_proposal_never_breaks_the_minimum_ratio(self):
        block = {**config.STRAT_TREND, "sl_atr_multiplier": 2.0, "tp_atr_multiplier": 3.05}
        result = self.proposal([record(-1.0, "stop_loss")] * 20, block)
        new_tp = result["params"].get("tp_atr_multiplier", 3.05)
        new_sl = result["params"].get("sl_atr_multiplier", 2.0)
        self.assertGreaterEqual(new_tp / new_sl, config.SELF_IMPROVE_MIN_RR)


class ShouldAdaptTest(TempState):

    def test_needs_minimum_trades(self):
        tracker = self.tracker()
        for _ in range(config.SELF_IMPROVE_MIN_TRADES - 1):
            tracker.record_trade(record(), 1000.0)
        self.assertFalse(tracker.should_adapt(NAME))
        tracker.record_trade(record(), 1000.0)
        self.assertTrue(tracker.should_adapt(NAME))

    def test_needs_new_trades_and_time_after_a_review(self):
        tracker = self.tracker()
        for _ in range(config.SELF_IMPROVE_MIN_TRADES):
            tracker.record_trade(record(), 1000.0)
        tracker.mark_retuned(NAME)
        self.assertFalse(tracker.should_adapt(NAME))

        later = datetime.now(tz=timezone.utc) + timedelta(hours=1)
        for _ in range(config.SELF_IMPROVE_MIN_NEW_TRADES):
            tracker.record_trade(record(when=later), 1000.0)
        self.assertFalse(tracker.should_adapt(NAME))  # Trade sufficienti, ma non è passato il tempo

        tracker._last_retune_per_strategy[NAME] = later - timedelta(hours=config.SELF_IMPROVE_RETUNE_HOURS + 1)
        self.assertTrue(tracker.should_adapt(NAME))

    def test_review_time_survives_a_restart(self):
        tracker = self.tracker()
        for _ in range(config.SELF_IMPROVE_MIN_TRADES):
            tracker.record_trade(record(), 1000.0)
        tracker.mark_retuned(NAME)
        self.assertFalse(self.tracker().should_adapt(NAME))


class MultiplierTest(TempState):

    def test_change_of_threshold_multiplier_is_reported(self):
        tracker = self.tracker()
        changes = []
        tracker.on_multiplier_change = changes.append
        for _ in range(12):
            tracker.record_trade(record(-1.0, "stop_loss"), 1000.0)
        self.assertTrue(changes)
        self.assertEqual(changes[0]["strategy"], NAME)
        self.assertEqual(changes[0]["from"], 1.0)


def metrics(trades=20, expectancy=0.2, drawdown=5.0):
    return {
        "trades": trades, "win_rate": 0.4, "expectancy_r": expectancy, "profit_factor": 1.2,
        "net_pnl": 10.0, "max_drawdown_pct": drawdown,
    }


class CompareShadowTest(unittest.TestCase):

    def test_clear_improvement(self):
        self.assertEqual(compare_shadow(metrics(expectancy=0.1), metrics(expectancy=0.25)), VERDICT_BETTER)

    def test_too_few_trades_decides_nothing(self):
        self.assertEqual(compare_shadow(metrics(trades=5), metrics()), VERDICT_INSUFFICIENT)
        self.assertEqual(compare_shadow(metrics(), metrics(trades=5)), VERDICT_INSUFFICIENT)

    def test_small_improvement_is_not_enough(self):
        self.assertEqual(compare_shadow(metrics(expectancy=0.1), metrics(expectancy=0.15)), VERDICT_NOT_BETTER)

    def test_losing_candidate_is_never_better(self):
        self.assertEqual(compare_shadow(metrics(expectancy=-0.5), metrics(expectancy=-0.1)), VERDICT_NOT_BETTER)

    def test_higher_drawdown_blocks_an_otherwise_better_candidate(self):
        result = compare_shadow(metrics(expectancy=0.1, drawdown=4.0), metrics(expectancy=0.3, drawdown=9.0))
        self.assertEqual(result, VERDICT_NOT_BETTER)


class FakeProcess:
    def poll(self):
        return 0


class CycleCase(TempState):

    def setUp(self):
        super().setUp()
        self.now = datetime.now(tz=timezone.utc)

    def build(self, mode=MODE_ACTIVE, losing=25):
        self.tracker_obj = self.tracker()
        for _ in range(losing):
            self.tracker_obj.record_trade(
                record(-1.0, "stop_loss", when=self.now - timedelta(days=1)), 1000.0
            )
        return self.manager(mode)

    def manager(self, mode):
        adaptation = AdaptationManager(self.tracker_obj, "demo", clock=lambda: self.now, mode=mode)
        risk = mock.Mock()
        self.strategy_manager = StrategyManager(risk, self.tracker_obj, adaptation.effective_blocks())
        adaptation.bind(self.strategy_manager)
        return adaptation

    def block(self, name=NAME):
        return next(b for b in self.strategy_manager.get_strategy_blocks() if b["name"] == name)

    def strategy(self, name=NAME):
        return next(s for s in self.strategy_manager._strategies if s.name == name)

    def events(self):
        return [e["event"] for e in self.log_events()]

    def proposed(self, adaptation):
        with mock.patch.object(adaptation, "_launch_review") as launch:
            adaptation.tick(1000.0)
        launch.assert_not_called()
        return adaptation._state[NAME]["candidate"]["params"]


class ProposalLifecycleTest(CycleCase):

    def test_proposal_is_logged_but_not_applied(self):
        adaptation = self.build()
        before = copy.deepcopy(self.block())
        params = self.proposed(adaptation)
        self.assertTrue(params)
        self.assertEqual(self.block(), before)
        self.assertEqual(self.events(), ["proposed"])

    def test_log_says_what_changes_and_why(self):
        adaptation = self.build()
        self.proposed(adaptation)
        entry = self.log_events()[0]
        self.assertEqual(entry["strategy"], NAME)
        self.assertEqual(entry["from"]["min_confidence"], config.STRAT_TREND["min_confidence"])
        self.assertIn("min_confidence", entry["reasons"])
        self.assertEqual(entry["dataset"], "demo")

    def test_review_waits_for_data_after_the_proposal(self):
        adaptation = self.build()
        self.proposed(adaptation)
        self.now += timedelta(days=config.SELF_IMPROVE_SHADOW_MIN_DAYS - 1)
        with mock.patch.object(adaptation, "_launch_review") as launch:
            adaptation.tick(1000.0)
        launch.assert_not_called()

    def test_review_starts_when_due_and_only_one_at_a_time(self):
        adaptation = self.build()
        self.proposed(adaptation)
        self.now += timedelta(days=config.SELF_IMPROVE_SHADOW_MIN_DAYS)
        process = mock.Mock()
        process.poll.return_value = None
        with mock.patch.object(adaptation, "_launch_review", return_value={
            "strategy": NAME, "process": process, "output": "x",
        }) as launch:
            adaptation.tick(1000.0)
            adaptation.tick(1000.0)
        self.assertEqual(launch.call_count, 1)

    def test_finished_review_is_read_from_its_output(self):
        adaptation = self.build()
        self.proposed(adaptation)
        output = os.path.join(self.tmp, "review.json")
        with open(output, "w", encoding="utf-8") as fh:
            json.dump({"active": metrics(expectancy=0.1), "candidate": metrics(expectancy=0.3)}, fh)
        adaptation._review = {"strategy": NAME, "process": FakeProcess(), "output": output}
        adaptation._finish_review()
        self.assertEqual(self.events()[-2:], ["shadow_compared", "applied"])
        self.assertFalse(os.path.exists(output))

    def test_failed_review_is_logged_and_keeps_the_proposal(self):
        adaptation = self.build()
        self.proposed(adaptation)
        adaptation._review = {"strategy": NAME, "process": FakeProcess(), "output": os.path.join(self.tmp, "none.json")}
        adaptation._finish_review()
        self.assertEqual(self.events()[-1], "shadow_review_failed")
        self.assertIn("candidate", adaptation._state[NAME])

    def test_errors_do_not_escape_into_the_trading_loop(self):
        adaptation = self.build()
        with mock.patch.object(adaptation, "_maybe_propose", side_effect=RuntimeError("boom")):
            adaptation.tick(1000.0)

    def test_off_mode_does_nothing(self):
        adaptation = self.build(mode=MODE_OFF)
        adaptation.tick(1000.0)
        self.assertEqual(self.events(), [])

    def test_invalid_mode_is_refused(self):
        self.tracker_obj = self.tracker()
        with self.assertRaises(ValueError):
            AdaptationManager(self.tracker_obj, "demo", mode="sempre")


class ApplyTest(CycleCase):

    def better_review(self, adaptation):
        adaptation.apply_review(NAME, metrics(expectancy=0.1), metrics(expectancy=0.3))

    def test_shadow_mode_records_but_never_applies(self):
        adaptation = self.build(mode=MODE_SHADOW)
        before = copy.deepcopy(self.block())
        self.proposed(adaptation)
        self.better_review(adaptation)
        self.assertEqual(self.block(), before)
        self.assertEqual(self.events()[-2:], ["shadow_compared", "not_applied_shadow_mode"])
        self.assertNotIn("candidate", adaptation._state[NAME])

    def test_active_mode_applies_a_better_candidate_to_the_running_strategy(self):
        adaptation = self.build()
        params = self.proposed(adaptation)
        self.better_review(adaptation)
        self.assertEqual(self.block()["min_confidence"], params["min_confidence"])
        self.assertEqual(self.strategy().cfg["scoring"]["min_confidence"], params["min_confidence"])
        self.assertEqual(self.events()[-1], "applied")

    def test_live_configuration_stays_untouched(self):
        before = copy.deepcopy(config.STRAT_TREND)
        adaptation = self.build()
        self.proposed(adaptation)
        self.better_review(adaptation)
        self.assertEqual(config.STRAT_TREND, before)

    def test_other_strategies_are_not_affected(self):
        adaptation = self.build()
        other = self.strategy("breakout")
        self.proposed(adaptation)
        self.better_review(adaptation)
        self.assertIs(self.strategy("breakout"), other)

    def test_worse_candidate_is_discarded(self):
        adaptation = self.build()
        before = copy.deepcopy(self.block())
        self.proposed(adaptation)
        adaptation.apply_review(NAME, metrics(expectancy=0.3), metrics(expectancy=0.1))
        self.assertEqual(self.block(), before)
        self.assertNotIn("candidate", adaptation._state[NAME])

    def test_too_few_trades_keeps_waiting_then_expires(self):
        adaptation = self.build()
        self.proposed(adaptation)
        adaptation.apply_review(NAME, metrics(trades=2), metrics(trades=2))
        self.assertIn("candidate", adaptation._state[NAME])
        self.now += timedelta(days=config.SELF_IMPROVE_SHADOW_MAX_DAYS)
        adaptation.apply_review(NAME, metrics(trades=2), metrics(trades=2))
        self.assertNotIn("candidate", adaptation._state[NAME])
        self.assertEqual(self.events()[-1], "shadow_expired")

    def test_applied_parameters_survive_a_restart(self):
        adaptation = self.build()
        params = self.proposed(adaptation)
        self.better_review(adaptation)
        self.manager(MODE_ACTIVE)
        self.assertEqual(self.block()["min_confidence"], params["min_confidence"])
        self.assertEqual(self.strategy().cfg["scoring"]["min_confidence"], params["min_confidence"])

    def test_edit_to_config_discards_stale_parameters(self):
        adaptation = self.build()
        self.proposed(adaptation)
        self.better_review(adaptation)
        with mock.patch.dict(config.STRAT_TREND, {"min_confidence": 75}):
            self.manager(MODE_ACTIVE)
            self.assertEqual(self.block()["min_confidence"], 75)
        self.assertIn("overrides_discarded", self.events())

    def test_unreadable_state_falls_back_to_config(self):
        path = config.SELF_IMPROVE_STATE_FILE.format(dataset="demo")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{ rotto")
        self.tracker_obj = self.tracker()
        self.manager(MODE_ACTIVE)
        self.assertEqual(self.block()["min_confidence"], config.STRAT_TREND["min_confidence"])


class RollbackTest(CycleCase):

    def applied(self):
        adaptation = self.build()
        self.original = copy.deepcopy(self.block())
        self.proposed(adaptation)
        adaptation.apply_review(NAME, metrics(expectancy=0.1), metrics(expectancy=0.3))
        self.now += timedelta(minutes=1)
        return adaptation

    def add_trades(self, count, r):
        later = self.now + timedelta(hours=1)
        for _ in range(count):
            self.tracker_obj.record_trade(record(r, "stop_loss", when=later), 1000.0)

    def check(self, adaptation):
        with mock.patch.object(adaptation, "_maybe_propose"), mock.patch.object(adaptation, "_maybe_start_review"):
            adaptation.tick(1000.0)

    def test_worse_results_restore_the_previous_parameters(self):
        adaptation = self.applied()
        adaptation._state[NAME]["applied"]["prior_expectancy"] = 0.3
        self.add_trades(config.SELF_IMPROVE_ROLLBACK_MIN_TRADES, -1.0)
        self.check(adaptation)
        self.assertEqual(self.block()["min_confidence"], self.original["min_confidence"])
        self.assertEqual(self.strategy().cfg["scoring"]["min_confidence"], self.original["min_confidence"])
        self.assertEqual(self.events()[-1], "rolled_back")
        self.assertEqual(adaptation._state[NAME]["active"], {})

    def test_good_results_confirm_the_change(self):
        adaptation = self.applied()
        applied_value = self.block()["min_confidence"]
        self.add_trades(config.SELF_IMPROVE_ROLLBACK_MIN_TRADES, 0.5)
        self.check(adaptation)
        self.assertEqual(self.block()["min_confidence"], applied_value)
        self.assertEqual(self.events()[-1], "confirmed")
        self.assertNotIn("applied", adaptation._state[NAME])

    def test_no_decision_before_enough_trades(self):
        adaptation = self.applied()
        applied_value = self.block()["min_confidence"]
        adaptation._state[NAME]["applied"]["prior_expectancy"] = 0.3
        self.add_trades(config.SELF_IMPROVE_ROLLBACK_MIN_TRADES - 1, -1.0)
        self.check(adaptation)
        self.assertEqual(self.block()["min_confidence"], applied_value)
        self.assertEqual(self.events()[-1], "applied")

    def test_trades_before_the_change_do_not_count(self):
        adaptation = self.applied()
        adaptation._state[NAME]["applied"]["prior_expectancy"] = 5.0
        self.check(adaptation)  # I 25 trade perdenti sono precedenti all'applicazione
        self.assertEqual(self.events()[-1], "applied")

    def test_no_new_proposal_while_a_change_is_being_watched(self):
        adaptation = self.applied()
        with mock.patch.object(self.tracker_obj, "should_adapt", return_value=True), \
             mock.patch.object(
                 self.tracker_obj, "propose_parameters",
                 return_value={"params": {}, "reasons": {}, "stats": {}},
             ) as propose:
            adaptation.tick(1000.0)
        self.assertNotIn(NAME, [call.args[1] for call in propose.call_args_list])

    def test_rollback_survives_a_restart_while_watching(self):
        self.applied()
        applied_value = self.block()["min_confidence"]
        restarted = self.manager(MODE_ACTIVE)
        self.assertEqual(self.block()["min_confidence"], applied_value)
        restarted._state[NAME]["applied"]["prior_expectancy"] = 0.3
        self.add_trades(config.SELF_IMPROVE_ROLLBACK_MIN_TRADES, -1.0)
        self.check(restarted)
        self.assertEqual(self.events()[-1], "rolled_back")
