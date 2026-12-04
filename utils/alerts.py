"""
utils/alerts.py
===============
Avvisi su Telegram per l'uso continuo. Ogni avviso finisce anche in logs/alerts.log,
quindi senza Telegram configurato il bot funziona e lascia comunque traccia.

Token e chat non stanno nel codice: si leggono dalle variabili d'ambiente
BOT_TELEGRAM_TOKEN e BOT_TELEGRAM_CHAT_ID.

L'invio avviene su un thread separato e non solleva mai eccezioni: un problema
di rete non deve fermare né rallentare la gestione delle posizioni.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
import queue
import threading
import time
from typing import Callable, Optional
import urllib.request

import config


def _post_telegram(token: str, chat_id: str, text: str) -> None:
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=config.ALERT_SEND_TIMEOUT_SECONDS):
        pass


class AlertSender:

    def __init__(
        self,
        token: Optional[str] = None,
        chat_id: Optional[str] = None,
        log_path: Optional[str] = None,
        post: Callable[[str, str, str], None] = _post_telegram,
        clock: Callable[[], float] = time.time,
    ):
        self._token   = token
        self._chat_id = chat_id
        self._path    = log_path or config.ALERT_LOG_FILE
        self._post    = post
        self._clock   = clock
        self._last_sent: dict[str, float] = {}
        self._queue: queue.Queue = queue.Queue(maxsize=100)
        self._lock   = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    @property
    def telegram_enabled(self) -> bool:
        return bool(self._token and self._chat_id)

    def send(self, key: str, text: str) -> bool:
        """
        key raggruppa gli avvisi uguali: si ripetono al massimo ogni
        ALERT_MIN_INTERVAL_SECONDS. Restituisce False se l'avviso è stato soppresso.
        """
        now = self._clock()
        with self._lock:
            last = self._last_sent.get(key)
            if last is not None and now - last < config.ALERT_MIN_INTERVAL_SECONDS:
                return False
            self._last_sent[key] = now

        self._write(text)
        if self.telegram_enabled:
            self._start_thread()
            try:
                self._queue.put_nowait(text)
            except queue.Full:
                self._write("Coda degli avvisi piena: avviso non inviato su Telegram")
        return True

    def flush(self, timeout: float = 5.0) -> None:
        """Attende gli invii in corso, senza andare oltre timeout: serve prima di uscire."""
        deadline = time.time() + timeout
        while self._queue.unfinished_tasks and time.time() < deadline:
            time.sleep(0.05)

    def _start_thread(self) -> None:
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._worker, name="alerts", daemon=True)
                self._thread.start()

    def _worker(self) -> None:
        while True:
            text = self._queue.get()
            try:
                self._post(self._token, self._chat_id, text)
            except Exception as exc:
                # Solo il tipo di errore: il messaggio potrebbe contenere l'URL col token
                self._write(f"Invio Telegram fallito: {type(exc).__name__}")
            finally:
                self._queue.task_done()

    def _write(self, text: str) -> None:
        try:
            directory = os.path.dirname(self._path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} | {text}\n")
        except OSError:
            pass


_default: Optional[AlertSender] = None


def _sender() -> AlertSender:
    global _default
    if _default is None:
        _default = AlertSender(
            token=os.environ.get("BOT_TELEGRAM_TOKEN"),
            chat_id=os.environ.get("BOT_TELEGRAM_CHAT_ID"),
        )
    return _default


def send_alert(key: str, text: str) -> bool:
    return _sender().send(key, text)


def flush_alerts(timeout: float = 5.0) -> None:
    _sender().flush(timeout)
