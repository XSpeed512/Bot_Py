"""
ops/supervisor.py
=================
Tiene acceso il bot: lo riavvia se si chiude per errore o se smette di dare il
battito. Non si collega a MT5 e non invia ordini.

Uso:
  python -m ops.supervisor            avvia il bot e lo sorveglia
  python -m ops.supervisor --paper    come sopra, in paper mode
  python -m ops.supervisor --stop     chiede l'arresto ordinato di bot e supervisore

Lo stato di rischio è su file: un riavvio non azzera pause e blocchi del drawdown.
Dopo un riavvio il bot riallinea posizioni e DB e aspetta la prossima candela chiusa.
"""

from __future__ import annotations

import argparse
import logging
from logging.handlers import RotatingFileHandler
import os
import signal
import subprocess
import sys
import time
from typing import Callable, Optional

import config
from ops import runtime
from utils.alerts import flush_alerts, send_alert

logger = logging.getLogger("supervisor")

_POLL_SECONDS = 5
_HUNG = -1


class Supervisor:

    def __init__(
        self,
        command: list[str],
        spawn: Optional[Callable] = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        alert: Callable[[str, str], bool] = send_alert,
        heartbeat: Callable[[], Optional[dict]] = runtime.read_heartbeat,
    ):
        self._command   = command
        self._spawn     = spawn or self._spawn_bot
        self._clock     = clock
        self._sleep     = sleep
        self._alert     = alert
        self._heartbeat = heartbeat
        self._failures  = 0

    def run(self) -> int:
        """Restituisce il codice di uscita del supervisore."""
        runtime.clear_stop()
        while True:
            started = self._clock()
            child = self._spawn(self._command)
            logger.info("Bot avviato, pid %s", getattr(child, "pid", "?"))
            code = self._watch(child, started)

            if code == 0:
                logger.info("Bot fermato in modo ordinato")
                return 0
            if code == runtime.EXIT_ALREADY_RUNNING:
                self._alert(
                    "supervisor_duplicate",
                    "Supervisore: un altro bot è già attivo su questo PC, non ne avvio un secondo.",
                )
                logger.error("Un altro bot è già attivo")
                return code

            if self._clock() - started >= config.RESTART_RESET_AFTER_SECONDS:
                self._failures = 0
            delay = config.RESTART_BACKOFF_SECONDS[
                min(self._failures, len(config.RESTART_BACKOFF_SECONDS) - 1)
            ]
            self._failures += 1

            cause = "non dava più segni di vita" if code == _HUNG else f"si è chiuso con codice {code}"
            logger.error("Il bot %s: riavvio tra %d secondi", cause, delay)
            self._alert("supervisor_restart", f"Il bot {cause}. Riavvio tra {delay} secondi.")

            if self._wait_or_stop(delay):
                runtime.clear_stop()
                logger.info("Arresto richiesto durante l'attesa del riavvio")
                return 0

    def _watch(self, child, started: float) -> int:
        stop_seen_at: Optional[float] = None
        while True:
            code = child.poll()
            if code is not None:
                if runtime.stop_requested():
                    runtime.clear_stop()
                    return 0
                return code

            now = self._clock()
            if runtime.stop_requested():
                # È il bot a fermarsi da solo; se è bloccato non può farlo
                stop_seen_at = stop_seen_at if stop_seen_at is not None else now
                if now - stop_seen_at >= config.STOP_TIMEOUT_SECONDS:
                    logger.error("Il bot non si ferma: chiusura forzata")
                    self._kill(child)
                    runtime.clear_stop()
                    return 0
            else:
                beat = self._heartbeat()
                last = max(started, beat["time"]) if beat else started
                if now - last >= config.HEARTBEAT_STALE_SECONDS:
                    self._kill(child)
                    return _HUNG

            self._sleep(_POLL_SECONDS)

    def _wait_or_stop(self, seconds: float) -> bool:
        waited = 0.0
        while waited < seconds:
            if runtime.stop_requested():
                return True
            self._sleep(_POLL_SECONDS)
            waited += _POLL_SECONDS
        return runtime.stop_requested()

    def _kill(self, child) -> None:
        child.kill()
        child.wait()

    @staticmethod
    def _spawn_bot(command: list[str]):
        """L'uscita della console serve per gli errori che il log del bot non può vedere."""
        path = config.BOT_CONSOLE_FILE
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        if os.path.exists(path):
            os.replace(path, f"{path}.prev")
        with open(path, "w", encoding="utf-8") as output:
            # Con la codifica della console di Windows i log con simboli darebbero errore
            env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
            return subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT, env=env)


def _configure_logging() -> None:
    """Un file a parte: su Windows due processi non possono ruotare lo stesso log."""
    directory = os.path.dirname(config.SUPERVISOR_LOG_FILE)
    if directory:
        os.makedirs(directory, exist_ok=True)
    handler = RotatingFileHandler(
        config.SUPERVISOR_LOG_FILE, maxBytes=1024 * 1024, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-8s | %(message)s"))
    logger.addHandler(handler)
    logger.addHandler(logging.StreamHandler())
    logger.setLevel(logging.INFO)


def main() -> None:
    parser = argparse.ArgumentParser(description="Supervisore di AdaptiveBot")
    parser.add_argument("--paper", action="store_true", help="Avvia il bot in paper mode")
    parser.add_argument("--stop", action="store_true", help="Chiede l'arresto ordinato ed esce")
    args = parser.parse_args()

    os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    if args.stop:
        runtime.request_stop()
        print("Arresto richiesto: bot e supervisore si fermeranno entro pochi secondi.")
        return

    _configure_logging()
    lock = runtime.SingleInstance(config.SUPERVISOR_LOCK_FILE)
    if not lock.acquire():
        logger.error("Un altro supervisore è già attivo")
        sys.exit(runtime.EXIT_ALREADY_RUNNING)

    # Con un segnale il supervisore chiede l'arresto e aspetta che il bot chiuda da solo
    def on_signal(_signum, _frame):
        runtime.request_stop()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), on_signal)

    command = [sys.executable, "main.py"] + (["--paper"] if args.paper else [])
    try:
        code = Supervisor(command).run()
    finally:
        flush_alerts()
        lock.release()
    sys.exit(code)


if __name__ == "__main__":
    main()
