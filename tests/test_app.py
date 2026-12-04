import ast
import glob
import http.client
import json
import os
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

import config
from app import services
from app.server import AppContext, create_server
from app.services import BacktestRunner, CommandError, Mt5Feed

COLUMNS = (
    "id INTEGER PRIMARY KEY, ticket INT, symbol TEXT, direction TEXT, strategy TEXT, regime TEXT, lot_size REAL, "
    "entry REAL, stop_loss REAL, take_profit REAL, exit_price REAL, exit_reason TEXT, result TEXT, pnl REAL, "
    "swap REAL, commission REAL, risk_amount REAL, confidence REAL, open_time TEXT, close_time TEXT, dataset TEXT"
)


class TempFilesCase(unittest.TestCase):

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = folder.name
        paths = {
            "DB_PATH": "trades.db", "LOG_FILE": "bot.log", "ALERT_LOG_FILE": "alerts.log",
            "BOT_LOCK_FILE": "bot.lock", "SUPERVISOR_LOCK_FILE": "sup.lock", "HEARTBEAT_FILE": "beat.json",
            "KILL_SWITCH_FILE": "kill", "STOP_REQUEST_FILE": "stop", "BT_RESULTS_DIR": "results",
        }
        for name, file in paths.items():
            patcher = mock.patch.object(config, name, os.path.join(self.dir, file))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.db = sqlite3.connect(config.DB_PATH)
        self.addCleanup(self.db.close)
        self.db.execute(f"CREATE TABLE trades ({COLUMNS})")

    def add_trade(self, pnl, strategy="breakout", dataset="demo", closed="2026-11-04T10:00:00", risk=10.0):
        self.db.execute(
            "INSERT INTO trades (ticket, symbol, direction, strategy, pnl, risk_amount, open_time, close_time, dataset) "
            "VALUES (1, 'EURUSD', 'BUY', ?, ?, ?, '2026-11-04T08:00:00', ?, ?)",
            (strategy, pnl, risk, closed, dataset),
        )
        self.db.commit()


class ReadOnlyGuaranteesTest(unittest.TestCase):

    def test_app_code_never_sends_orders_or_writes_to_the_db(self):
        for path in glob.glob(os.path.join(services.ROOT, "app", "*.py")):
            with open(path, encoding="utf-8") as fh:
                source = fh.read()
            tree = ast.parse(source)
            names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
            self.assertNotIn("order_send", names, path)
            self.assertNotIn("--save-db", source, path)
            for word in ("INSERT ", "UPDATE ", "DELETE "):
                self.assertNotIn(word, source, path)

    def test_db_connection_refuses_writes(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(config, "DB_PATH", os.path.join(folder, "t.db")):
            first = sqlite3.connect(config.DB_PATH)
            first.execute("CREATE TABLE t (a INT)")
            first.close()
            with services._connect() as connection, self.assertRaises(sqlite3.OperationalError):
                connection.execute("INSERT INTO t VALUES (1)")


class TradesTest(TempFilesCase):

    def test_stats_keep_datasets_apart(self):
        self.add_trade(30.0)
        self.add_trade(-10.0)
        self.add_trade(500.0, dataset="backtest")
        stats = services.group_stats(services._closed_rows("demo"))
        self.assertEqual(stats["trades"], 2)
        self.assertEqual(stats["net_pnl"], 20.0)
        self.assertAlmostEqual(stats["profit_factor"], 3.0)
        self.assertAlmostEqual(stats["expectancy_r"], 1.0)

    def test_filters_and_paging(self):
        for _ in range(3):
            self.add_trade(1.0, strategy="breakout")
        self.add_trade(1.0, strategy="pullback_trend")
        result = services.list_trades("demo", strategy="breakout", limit=2)
        self.assertEqual(result["total"], 3)
        self.assertEqual(len(result["trades"]), 2)

    def test_filter_value_cannot_change_the_query(self):
        self.add_trade(1.0)
        self.assertEqual(services.list_trades("demo", symbol="x' OR '1'='1")["total"], 0)

    def test_equity_starts_from_current_balance_minus_results(self):
        self.add_trade(100.0, closed="2026-11-03T10:00:00")
        self.add_trade(-40.0, closed="2026-11-04T10:00:00")
        points = services.equity_curve("demo", 1060.0)
        self.assertEqual([p["value"] for p in points], [1100.0, 1060.0])

    def test_time_is_shown_in_italian_hours(self):
        self.add_trade(1.0)
        marker = services.trade_markers("demo", "EURUSD")[0]
        # Il DB dice 08:00 UTC: a novembre in Italia sono le 09:00
        self.assertEqual(marker["time"] % 86400, 9 * 3600)


class LogsTest(TempFilesCase):

    def test_only_important_lines_most_recent_first(self):
        with open(config.LOG_FILE, "w", encoding="utf-8") as fh:
            fh.write("2026-11-04 10:00:00 | INFO     | main | routine\n")
            fh.write("2026-11-04 11:00:00 | ERROR    | main | guasto\n")
        with open(config.ALERT_LOG_FILE, "w", encoding="utf-8") as fh:
            fh.write("2026-11-04 12:00:00 | Bot avviato\n")
        logs = services.main_logs()
        self.assertEqual([entry["text"] for entry in logs], ["Bot avviato", "guasto"])


class CommandsTest(TempFilesCase):

    def test_start_runs_the_supervisor_without_touching_orders(self):
        spawn = mock.Mock()
        services.start_bot(paper=True, spawn=spawn)
        command = spawn.call_args.args[0]
        self.assertEqual(command[1:], ["-m", "ops.supervisor", "--paper"])

    def test_start_is_refused_while_the_bot_runs(self):
        lock = services.runtime.SingleInstance(config.BOT_LOCK_FILE)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        spawn = mock.Mock()
        # Lo stesso processo su Windows ottiene comunque il rifiuto del blocco
        with mock.patch.object(services, "lock_is_held", return_value=True):
            with self.assertRaises(CommandError):
                services.start_bot(paper=False, spawn=spawn)
        spawn.assert_not_called()

    def test_stop_uses_the_stop_request_file(self):
        with mock.patch.object(services, "lock_is_held", return_value=True):
            services.stop_bot()
        self.assertTrue(os.path.exists(config.STOP_REQUEST_FILE))

    def test_stop_is_refused_when_nothing_runs(self):
        with self.assertRaises(CommandError):
            services.stop_bot()
        self.assertFalse(os.path.exists(config.STOP_REQUEST_FILE))

    def test_old_heartbeat_does_not_look_like_a_running_bot(self):
        with open(config.HEARTBEAT_FILE, "w", encoding="utf-8") as fh:
            json.dump({"time": 1000.0, "balance": 5.0}, fh)
        state = services.status(now=1001.0)
        self.assertFalse(state["running"])
        self.assertIsNone(state["balance"])


class BacktestTest(TempFilesCase):

    def runner(self):
        process = mock.Mock()
        process.poll.return_value = None
        return BacktestRunner(spawn=mock.Mock(return_value=process), output_path=os.path.join(self.dir, "bt.log"))

    def test_command_never_saves_to_the_db(self):
        runner = self.runner()
        runner.start(2, walk_forward=True, monte_carlo=True, balance=100.0)
        command = runner._spawn.call_args.args[0]
        self.assertEqual(
            command[1:],
            ["-m", "backtest.historical_runner", "--years", "2", "--walk-forward", "--monte-carlo", "--balance", "100.00"],
        )

    def test_one_at_a_time(self):
        runner = self.runner()
        runner.start()
        with self.assertRaises(CommandError):
            runner.start()

    def test_bad_values_are_refused(self):
        runner = self.runner()
        with self.assertRaises(CommandError):
            runner.start(years=0)
        with self.assertRaises(CommandError):
            runner.start(balance=-1.0)

    def test_output_hides_threshold_noise(self):
        runner = self.runner()
        runner.start()
        with open(os.path.join(self.dir, "bt.log"), "w", encoding="utf-8") as fh:
            fh.write("Win rate 30% below threshold 40%\nFold 1/5\n")
        self.assertEqual(runner.state()["lines"], ["Fold 1/5"])

    def test_result_id_cannot_escape_the_results_folder(self):
        self.assertIsNone(services.read_result("../../config"))


class CreateStrategyTest(TempFilesCase):

    def test_creates_valid_python_that_cannot_open_trades(self):
        with mock.patch.object(services, "ROOT", self.dir):
            services.create_strategy("my_idea", directory=self.dir)
        with open(os.path.join(self.dir, "my_idea.py"), encoding="utf-8") as fh:
            source = fh.read()
        ast.parse(source)
        self.assertIn("class MyIdeaStrategy(BaseStrategy)", source)
        self.assertIn('return "my_idea"', source)

    def test_bad_names_and_overwrites_are_refused(self):
        for name in ("", "A", "../evil", "con spazio", "trend_following"):
            with self.assertRaises(CommandError, msg=name):
                services.create_strategy(name, directory=self.dir)
        with mock.patch.object(services, "ROOT", self.dir):
            services.create_strategy("my_idea", directory=self.dir)
            with self.assertRaises(CommandError):
                services.create_strategy("my_idea", directory=self.dir)


class FreezeTest(unittest.TestCase):

    def test_changed_file_is_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, "a.py"), "w", encoding="utf-8") as fh:
                fh.write("x")
            frozen = os.path.join(folder, "frozen.json")
            with open(frozen, "w", encoding="utf-8") as fh:
                json.dump({"since": "oggi", "files": {"a.py": "impronta diversa"}}, fh)
            with mock.patch.object(services, "ROOT", folder), mock.patch.object(services, "FROZEN_FILE", frozen):
                state = services.freeze_state()
        self.assertFalse(state["unchanged"])
        self.assertEqual(state["changed"], ["a.py"])


class ReferenceRunTest(TempFilesCase):

    def add_result(self, run_id, net):
        folder = os.path.join(config.BT_RESULTS_DIR, run_id)
        os.makedirs(folder)
        with open(os.path.join(folder, "summary.json"), "w", encoding="utf-8") as fh:
            json.dump({"by_strategy": {"breakout": {"net_pnl": net}}}, fh)

    def test_comparison_stays_on_the_frozen_run_after_a_newer_backtest(self):
        self.add_result("20260101_000000", 111.0)
        self.add_result("20260202_000000", 999.0)
        frozen = os.path.join(self.dir, "frozen.json")
        with open(frozen, "w", encoding="utf-8") as fh:
            json.dump({"reference_run": "20260101_000000", "files": {}}, fh)
        with mock.patch.object(services, "FROZEN_FILE", frozen):
            items = services.strategies("demo")["strategies"]
        breakout = next(item for item in items if item["name"] == "breakout")
        self.assertEqual(breakout["backtest"]["net_pnl"], 111.0)


class FeedTest(unittest.TestCase):

    def test_unreachable_terminal_gives_no_data_and_no_crash(self):
        api = mock.Mock()
        api.initialize.return_value = False
        feed = Mt5Feed(api=api)
        self.assertIsNone(feed.account())
        self.assertIsNone(feed.positions())
        with self.assertRaises(CommandError):
            feed.candles("NON_ESISTE", "H1")

    def test_position_fields(self):
        api = mock.Mock(POSITION_TYPE_BUY=0)
        api.positions_get.return_value = [SimpleNamespace(
            ticket=5, symbol="EURUSD", type=0, volume=0.1, price_open=1.1, sl=1.0, tp=1.2, profit=3.0, swap=0.0,
        )]
        rows = Mt5Feed(api=api).positions()
        self.assertEqual(rows[0]["direction"], "BUY")
        self.assertEqual(rows[0]["stop_loss"], 1.0)


class ServerTest(TempFilesCase):

    def setUp(self):
        super().setUp()
        feed = mock.Mock()
        feed.account.return_value = None
        self.ctx = AppContext(feed=feed, backtests=mock.Mock())
        self.server = create_server(self.ctx)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, data

    def test_listens_only_on_this_pc(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_command_without_code_is_refused(self):
        status, _ = self.request("POST", "/api/bot/kill-switch", {"active": True})
        self.assertEqual(status, 403)
        self.assertFalse(os.path.exists(config.KILL_SWITCH_FILE))

    def test_command_with_code_works(self):
        status, _ = self.request("POST", "/api/bot/kill-switch", {"active": True}, {"X-App-Token": self.ctx.token})
        self.assertEqual(status, 200)
        self.assertTrue(os.path.exists(config.KILL_SWITCH_FILE))

    def test_other_hosts_are_refused(self):
        status, _ = self.request("GET", "/api/status", headers={"Host": "sito-esterno.example"})
        self.assertEqual(status, 403)

    def test_page_carries_the_code(self):
        status, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(self.ctx.token.encode(), body)

    def test_static_files_cannot_read_outside_the_app(self):
        status, _ = self.request("GET", "/../config.py")
        self.assertEqual(status, 404)

    def test_status_answers_with_terminal_down(self):
        status, body = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertIsNone(json.loads(body)["account"])

    def test_refused_command_explains_why(self):
        status, body = self.request("POST", "/api/bot/stop", {}, {"X-App-Token": self.ctx.token})
        self.assertEqual(status, 400)
        self.assertIn("non è attivo", json.loads(body)["error"])


if __name__ == "__main__":
    unittest.main()
