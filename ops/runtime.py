"""
ops/runtime.py
==============
Ciò che bot e supervisore si scambiano tramite file: battito, kill switch,
richiesta di arresto e blocco contro le doppie istanze.
"""

from __future__ import annotations

import json
import msvcrt
import os
import time
from typing import Callable, Optional

import config

EXIT_ALREADY_RUNNING = 3


# ─── Battito ──────────────────────────────────────────────────────

def write_heartbeat(path: Optional[str] = None, **fields) -> None:
    """Scrittura atomica: chi legge non vede mai un file a metà. Un errore non ferma il bot."""
    path = path or config.HEARTBEAT_FILE
    temporary = f"{path}.tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as fh:
            json.dump({"time": time.time(), **fields}, fh)
        os.replace(temporary, path)
    except OSError:
        pass


def read_heartbeat(path: Optional[str] = None) -> Optional[dict]:
    try:
        with open(path or config.HEARTBEAT_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("time"), (int, float)) else None


def status_text(path: Optional[str] = None, now: Optional[float] = None) -> str:
    beat = read_heartbeat(path)
    lines = []
    if beat is None:
        lines.append("Bot: nessun battito registrato")
    else:
        age = (now if now is not None else time.time()) - beat["time"]
        state = "attivo" if age <= config.HEARTBEAT_STALE_SECONDS else "FERMO O BLOCCATO"
        lines.append(f"Bot: {state}, ultimo battito {age:.0f} secondi fa")
        lines.append(
            f"Conto: balance {beat.get('balance')} | equity {beat.get('equity')} | "
            f"terminale connesso: {beat.get('connected')} | paper: {beat.get('paper')}"
        )
        lines.append(f"Blocco delle nuove entrate: {beat.get('block_reason') or 'nessuno'}")
    lines.append(f"Kill switch manuale: {'ATTIVO' if kill_switch_active() else 'spento'}")
    return "\n".join(lines)


# ─── Kill switch e arresto ────────────────────────────────────────

def kill_switch_active() -> bool:
    return os.path.exists(config.KILL_SWITCH_FILE)


def set_kill_switch(active: bool) -> None:
    """Sopravvive ai riavvii: resta attivo finché non viene spento a mano."""
    if active:
        with open(config.KILL_SWITCH_FILE, "w", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S"))
    elif os.path.exists(config.KILL_SWITCH_FILE):
        os.remove(config.KILL_SWITCH_FILE)


def stop_requested() -> bool:
    return os.path.exists(config.STOP_REQUEST_FILE)


def request_stop() -> None:
    with open(config.STOP_REQUEST_FILE, "w", encoding="utf-8") as fh:
        fh.write(time.strftime("%Y-%m-%d %H:%M:%S"))


def clear_stop() -> None:
    if os.path.exists(config.STOP_REQUEST_FILE):
        os.remove(config.STOP_REQUEST_FILE)


# ─── Istanza unica ────────────────────────────────────────────────

class SingleInstance:
    """
    Due bot sullo stesso conto aprirebbero ordini doppi. Il blocco è del sistema
    operativo, quindi sparisce da solo anche se il processo muore.
    """

    def __init__(self, path: str):
        self._path = path
        self._file = None

    def acquire(self) -> bool:
        handle = open(self._path, "a+b")
        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            handle.close()
            return False
        self._file = handle
        return True

    def release(self) -> None:
        if self._file is None:
            return
        try:
            self._file.seek(0)
            msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        self._file.close()
        self._file = None


# ─── Connessione al terminale ─────────────────────────────────────

class ConnectionWatch:
    """Distingue un'interruzione vera da un attimo di assenza e scandisce i tentativi di riconnessione."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._down_since: Optional[float] = None
        self._announced = False
        self._last_retry = 0.0

    def update(self, connected: bool) -> Optional[str]:
        """Restituisce "lost" o "restored" una sola volta per interruzione, altrimenti None."""
        now = self._clock()
        if connected:
            announced = self._announced
            self._down_since = None
            self._announced = False
            return "restored" if announced else None

        if self._down_since is None:
            self._down_since = now
            self._last_retry = now
        if not self._announced and now - self._down_since >= config.CONNECTION_LOST_GRACE_SECONDS:
            self._announced = True
            return "lost"
        return None

    def retry_due(self) -> bool:
        if self._down_since is None:
            return False
        now = self._clock()
        if now - self._last_retry >= config.RECONNECT_INTERVAL_SECONDS:
            self._last_retry = now
            return True
        return False
