import json
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import config
from ops import runtime
from ops.supervisor import Supervisor
from utils.alerts import AlertSender


class FilesCase(unittest.TestCase):
    """Porta i file di stato in una cartella temporanea."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        for name, file in (
            ("HEARTBEAT_FILE", "heartbeat.json"),
            ("KILL_SWITCH_FILE", "KILL"),
            ("STOP_REQUEST_FILE", "STOP"),
            ("ALERT_LOG_FILE", "alerts.log"),
        ):
            patcher = mock.patch.object(config, name, os.path.join(self.dir.name, file))
            patcher.start()
            self.addCleanup(patcher.stop)


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class HeartbeatTest(FilesCase):

    def test_round_trip(self):
        runtime.write_heartbeat(balance=100.0)
        self.assertEqual(runtime.read_heartbeat()["balance"], 100.0)

    def test_missing_or_broken_file_gives_nothing(self):
        self.assertIsNone(runtime.read_heartbeat())
        with open(config.HEARTBEAT_FILE, "w") as fh:
            fh.write("{non json")
        self.assertIsNone(runtime.read_heartbeat())

    def test_write_error_does_not_raise(self):
        runtime.write_heartbeat(os.path.join(self.dir.name, "missing", "x.json"), a=1)

    def test_status_tells_a_stale_bot_apart(self):
        with open(config.HEARTBEAT_FILE, "w") as fh:
            json.dump({"time": 1000.0, "balance": 5.0}, fh)
        self.assertIn("attivo", runtime.status_text(now=1010.0))
        self.assertIn("FERMO", runtime.status_text(now=1000.0 + config.HEARTBEAT_STALE_SECONDS + 1))

    def test_status_shows_kill_switch(self):
        self.assertIn("spento", runtime.status_text())
        runtime.set_kill_switch(True)
        self.assertIn("ATTIVO", runtime.status_text())


class KillSwitchTest(FilesCase):

    def test_on_and_off(self):
        self.assertFalse(runtime.kill_switch_active())
        runtime.set_kill_switch(True)
        self.assertTrue(runtime.kill_switch_active())
        runtime.set_kill_switch(False)
        self.assertFalse(runtime.kill_switch_active())
        runtime.set_kill_switch(False)

    def test_blocks_entries_even_with_a_healthy_account(self):
        import main

        market = mock.Mock()
        market.get_account_snapshot.return_value = {"balance": 1000.0, "equity": 1000.0, "login": 1}
        risk = mock.Mock()
        risk.entry_block_reason.return_value = None
        runtime.set_kill_switch(True)
        with mock.patch("MetaTrader5.positions_get", return_value=()), \
             mock.patch.object(main, "send_alert") as alert:
            self.assertEqual(main._sync_risk_state(market, risk), "manual_kill_switch")
            alert.assert_called_once()
        # Il conto continua a essere aggiornato: i limiti di perdita non si fermano
        risk.update_account.assert_called_once()
        runtime.set_kill_switch(False)
        with mock.patch("MetaTrader5.positions_get", return_value=()), mock.patch.object(main, "send_alert"):
            self.assertIsNone(main._sync_risk_state(market, risk))


class SingleInstanceTest(FilesCase):

    def test_second_holder_is_refused_until_release(self):
        path = os.path.join(self.dir.name, "x.lock")
        first, second = runtime.SingleInstance(path), runtime.SingleInstance(path)
        self.assertTrue(first.acquire())
        self.assertFalse(second.acquire())
        first.release()
        self.assertTrue(second.acquire())
        second.release()

    def test_lock_disappears_with_a_dead_process(self):
        path = os.path.join(self.dir.name, "x.lock")
        code = (
            "import os, sys, msvcrt\n"
            f"h = open({path!r}, 'a+b'); h.seek(0); msvcrt.locking(h.fileno(), msvcrt.LK_NBLCK, 1)\n"
            "os._exit(0)\n"
        )
        subprocess.run([sys.executable, "-I", "-c", code], check=True, timeout=30)
        lock = runtime.SingleInstance(path)
        self.assertTrue(lock.acquire())
        lock.release()


class ConnectionWatchTest(unittest.TestCase):

    def test_short_gap_is_silent(self):
        clock = Clock()
        watch = runtime.ConnectionWatch(clock)
        self.assertIsNone(watch.update(False))
        clock.now += config.CONNECTION_LOST_GRACE_SECONDS - 1
        self.assertIsNone(watch.update(False))
        self.assertIsNone(watch.update(True))

    def test_lost_and_restored_announced_once(self):
        clock = Clock()
        watch = runtime.ConnectionWatch(clock)
        watch.update(False)
        clock.now += config.CONNECTION_LOST_GRACE_SECONDS
        self.assertEqual(watch.update(False), "lost")
        self.assertIsNone(watch.update(False))
        self.assertEqual(watch.update(True), "restored")
        self.assertIsNone(watch.update(True))

    def test_retries_are_spaced_and_stop_when_connected(self):
        clock = Clock()
        watch = runtime.ConnectionWatch(clock)
        self.assertFalse(watch.retry_due())
        watch.update(False)
        self.assertFalse(watch.retry_due())
        clock.now += config.RECONNECT_INTERVAL_SECONDS
        self.assertTrue(watch.retry_due())
        self.assertFalse(watch.retry_due())
        watch.update(True)
        clock.now += config.RECONNECT_INTERVAL_SECONDS
        self.assertFalse(watch.retry_due())


class FakeChild:
    """Termina con exit_code dopo il numero di controlli indicato; None = non termina mai."""

    def __init__(self, exit_code=None, polls=1, on_poll=None):
        self.exit_code, self.polls, self.on_poll = exit_code, polls, on_poll
        self.killed = False

    def poll(self):
        if self.on_poll:
            self.on_poll()
        if self.killed:
            return -9
        if self.exit_code is None:
            return None
        self.polls -= 1
        return self.exit_code if self.polls <= 0 else None

    def kill(self):
        self.killed = True

    def wait(self):
        return -9


class SupervisorTest(FilesCase):

    def supervise(self, children, heartbeat=None):
        self.clock = Clock()
        self.alerts = []
        self.spawned = 0
        pending = list(children)

        def spawn(_command):
            self.spawned += 1
            return pending.pop(0)

        supervisor = Supervisor(
            ["bot"], spawn=spawn, clock=self.clock, sleep=self.clock.sleep,
            alert=lambda key, text: self.alerts.append(key) or True,
            heartbeat=heartbeat or (lambda: {"time": self.clock.now}),
        )
        return supervisor.run()

    def test_clean_exit_is_not_restarted(self):
        self.assertEqual(self.supervise([FakeChild(0)]), 0)
        self.assertEqual(self.spawned, 1)

    def test_crash_restarts_with_alert(self):
        self.assertEqual(self.supervise([FakeChild(1), FakeChild(0)]), 0)
        self.assertEqual(self.spawned, 2)
        self.assertIn("supervisor_restart", self.alerts)

    def test_backoff_grows(self):
        sleeps = []
        original = Clock.sleep

        def recording(clock, seconds):
            sleeps.append(seconds)
            original(clock, seconds)

        with mock.patch.object(Clock, "sleep", recording):
            self.supervise([FakeChild(1), FakeChild(1), FakeChild(1), FakeChild(0)])
        polls = config.RESTART_BACKOFF_SECONDS
        self.assertEqual(sum(sleeps), polls[0] + polls[1] + polls[2])

    def test_second_bot_is_not_retried(self):
        self.assertEqual(self.supervise([FakeChild(runtime.EXIT_ALREADY_RUNNING)]), runtime.EXIT_ALREADY_RUNNING)
        self.assertEqual(self.spawned, 1)
        self.assertIn("supervisor_duplicate", self.alerts)

    def test_stale_heartbeat_kills_and_restarts(self):
        hung = FakeChild(None)
        code = self.supervise([hung, FakeChild(0)], heartbeat=lambda: {"time": 0.0})
        self.assertEqual(code, 0)
        self.assertTrue(hung.killed)
        self.assertEqual(self.spawned, 2)

    def test_old_heartbeat_gives_grace_after_spawn(self):
        # Il battito della vecchia esecuzione non deve far uccidere il bot appena partito
        slow = FakeChild(0, polls=3)
        self.assertEqual(self.supervise([slow], heartbeat=lambda: {"time": 0.0}), 0)
        self.assertFalse(slow.killed)

    def test_stop_request_ends_the_bot_and_the_supervisor(self):
        def later():
            if self.clock.now > 1010:
                runtime.request_stop()

        child = FakeChild(0, polls=4, on_poll=later)
        self.assertEqual(self.supervise([child]), 0)
        self.assertEqual(self.spawned, 1)
        self.assertFalse(runtime.stop_requested())

    def test_stuck_bot_is_killed_after_the_stop_timeout(self):
        stuck = FakeChild(None, on_poll=runtime.request_stop)
        self.assertEqual(self.supervise([stuck]), 0)
        self.assertTrue(stuck.killed)
        self.assertFalse(runtime.stop_requested())

    def test_stop_during_the_wait_prevents_the_restart(self):
        def stop_then_crash():
            runtime.request_stop()

        crash = FakeChild(1)
        original = Supervisor._wait_or_stop

        def wait(supervisor, seconds):
            stop_then_crash()
            return original(supervisor, seconds)

        with mock.patch.object(Supervisor, "_wait_or_stop", wait):
            self.assertEqual(self.supervise([crash]), 0)
        self.assertEqual(self.spawned, 1)

    def test_stale_stop_file_does_not_stop_a_new_start(self):
        runtime.request_stop()
        crash_then_clean = [FakeChild(1), FakeChild(0)]
        self.assertEqual(self.supervise(crash_then_clean), 0)
        self.assertEqual(self.spawned, 2)


class AlertTest(FilesCase):

    def sender(self, post=None, token="t", chat="c"):
        self.clock = Clock()
        self.sent = []
        return AlertSender(
            token=token, chat_id=chat, log_path=config.ALERT_LOG_FILE,
            post=post or (lambda t, c, text: self.sent.append(text)), clock=self.clock,
        )

    def log(self):
        with open(config.ALERT_LOG_FILE, encoding="utf-8") as fh:
            return fh.read()

    def test_sent_and_logged(self):
        sender = self.sender()
        self.assertTrue(sender.send("a", "ciao"))
        sender.flush()
        self.assertEqual(self.sent, ["ciao"])
        self.assertIn("ciao", self.log())

    def test_without_telegram_only_logs(self):
        sender = self.sender(token=None, chat=None)
        self.assertFalse(sender.telegram_enabled)
        self.assertTrue(sender.send("a", "ciao"))
        self.assertEqual(self.sent, [])
        self.assertIn("ciao", self.log())

    def test_repeats_are_suppressed_for_a_while(self):
        sender = self.sender()
        self.assertTrue(sender.send("a", "uno"))
        self.assertFalse(sender.send("a", "due"))
        self.assertTrue(sender.send("b", "altro"))
        self.clock.now += config.ALERT_MIN_INTERVAL_SECONDS
        self.assertTrue(sender.send("a", "tre"))

    def test_network_error_does_not_raise_or_leak_the_token(self):
        def fail(_token, _chat, _text):
            raise OSError("https://api.telegram.org/botSEGRETO/sendMessage")

        sender = self.sender(post=fail)
        self.assertTrue(sender.send("a", "ciao"))
        sender.flush()
        self.assertIn("OSError", self.log())
        self.assertNotIn("SEGRETO", self.log())


class MarketConnectionTest(unittest.TestCase):

    def test_is_connected_reads_the_terminal(self):
        from data.market_data import MarketData

        with mock.patch("MetaTrader5.terminal_info", return_value=None):
            self.assertFalse(MarketData().is_connected())
        with mock.patch("MetaTrader5.terminal_info", return_value=SimpleNamespace(connected=False)):
            self.assertFalse(MarketData().is_connected())
        with mock.patch("MetaTrader5.terminal_info", return_value=SimpleNamespace(connected=True)):
            self.assertTrue(MarketData().is_connected())

    def test_connect_without_account_fails_instead_of_crashing(self):
        from data.market_data import MarketData

        with mock.patch("MetaTrader5.initialize", return_value=True), \
             mock.patch("MetaTrader5.login", return_value=True), \
             mock.patch("MetaTrader5.account_info", return_value=None), \
             mock.patch("MetaTrader5.last_error", return_value=(0, "")):
            self.assertFalse(MarketData().connect())
