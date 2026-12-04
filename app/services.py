"""
app/services.py
===============
Cosa sa fare l'app: legge DB, log, risultati e stato del bot, e dà i comandi
con gli stessi meccanismi della riga di comando.

Non invia ordini e non modifica la configurazione. Il bot gira in un processo
separato: chiudere l'app non lo ferma.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Callable, Iterator, Optional
from zoneinfo import ZoneInfo

import config
from ops import runtime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FROZEN_FILE = os.path.join(ROOT, "app", "frozen.json")
BACKTEST_OUTPUT = "logs/app_backtest.log"

_ROME = ZoneInfo("Europe/Rome")
_LOG_TAIL_BYTES = 256 * 1024
_MAX_TRADES = 500
_TRADE_COLUMNS = (
    "id", "ticket", "symbol", "direction", "strategy", "regime", "lot_size", "entry", "stop_loss",
    "take_profit", "exit_price", "exit_reason", "result", "pnl", "swap", "commission", "risk_amount",
    "confidence", "open_time", "close_time", "dataset",
)
_STRATEGY_FIELDS = (
    "enabled", "regimes", "session_filter", "min_confidence", "min_quality", "sl_atr_multiplier",
    "tp_atr_multiplier", "kelly_fraction", "breakeven_r", "trailing_start_r",
)
_STRATEGY_NAME = re.compile(r"^[a-z][a-z0-9_]{2,40}$")


class CommandError(Exception):
    """Comando rifiutato: il messaggio è pensato per chi usa l'app."""


def parse_db_time(value: Optional[str]) -> Optional[datetime]:
    """Il DB scrive ora UTC, con o senza fuso esplicito."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


def rome_wall_seconds(moment: datetime) -> int:
    """Lightweight Charts mostra i secondi così come sono: si passa l'ora italiana."""
    local = moment.astimezone(_ROME).replace(tzinfo=timezone.utc)
    return int(local.timestamp())


# ─── Database, in sola lettura ────────────────────────────────────

@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    """Connessione breve: su Windows una lasciata aperta tiene occupato il file del DB."""
    path = os.path.abspath(config.DB_PATH).replace("\\", "/")
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


def _closed_rows(dataset: str) -> list[sqlite3.Row]:
    with _connect() as db:
        return db.execute(
            "SELECT * FROM trades WHERE dataset = ? AND close_time IS NOT NULL ORDER BY close_time",
            (dataset,),
        ).fetchall()


def group_stats(rows: list) -> dict:
    pnl = [row["pnl"] or 0.0 for row in rows]
    wins = sum(value for value in pnl if value > 0)
    losses = -sum(value for value in pnl if value < 0)
    r_values = [
        (row["pnl"] or 0.0) / row["risk_amount"] for row in rows if (row["risk_amount"] or 0) > 0
    ]
    return {
        "trades": len(rows),
        "win_rate": sum(1 for value in pnl if value > 0) / len(rows) if rows else None,
        "profit_factor": wins / losses if losses > 0 else None,
        "expectancy_r": sum(r_values) / len(r_values) if r_values else None,
        "net_pnl": round(sum(pnl), 2),
    }


def list_trades(dataset: str = "demo", symbol: str = "", strategy: str = "",
                limit: int = 100, offset: int = 0) -> dict:
    where, values = ["dataset = ?"], [dataset]
    if symbol:
        where.append("symbol = ?")
        values.append(symbol)
    if strategy:
        where.append("strategy = ?")
        values.append(strategy)
    condition = " AND ".join(where)
    limit = max(1, min(limit, _MAX_TRADES))
    with _connect() as db:
        total = db.execute(f"SELECT COUNT(*) FROM trades WHERE {condition}", values).fetchone()[0]
        rows = db.execute(
            f"SELECT {', '.join(_TRADE_COLUMNS)} FROM trades WHERE {condition} "
            "ORDER BY open_time DESC LIMIT ? OFFSET ?",
            [*values, limit, max(0, offset)],
        ).fetchall()
        datasets = [r[0] for r in db.execute("SELECT DISTINCT dataset FROM trades ORDER BY 1")]
    return {"total": total, "trades": [dict(row) for row in rows], "datasets": datasets}


def equity_curve(dataset: str, balance: Optional[float]) -> list[dict]:
    """Saldo dopo ogni trade chiuso; il punto di partenza si ricava dal saldo attuale."""
    rows = _closed_rows(dataset)
    if not rows:
        return []
    total = sum(row["pnl"] or 0.0 for row in rows)
    level = (balance - total) if balance is not None else 0.0
    points, last = [], None
    for row in rows:
        moment = parse_db_time(row["close_time"])
        if moment is None:
            continue
        level += row["pnl"] or 0.0
        when = rome_wall_seconds(moment)
        if when == last:
            points[-1]["value"] = round(level, 2)
        else:
            points.append({"time": when, "value": round(level, 2)})
        last = when
    return points


def trade_markers(dataset: str, symbol: str) -> list[dict]:
    with _connect() as db:
        rows = db.execute(
            "SELECT symbol, direction, strategy, open_time, close_time, pnl FROM trades "
            "WHERE dataset = ? AND symbol = ? ORDER BY open_time",
            (dataset, symbol),
        ).fetchall()
    markers = []
    for row in rows:
        opened, closed = parse_db_time(row["open_time"]), parse_db_time(row["close_time"])
        if opened:
            markers.append({
                "time": rome_wall_seconds(opened), "kind": "entry",
                "buy": (row["direction"] or "").upper() == "BUY", "text": row["strategy"] or "",
            })
        if closed:
            markers.append({
                "time": rome_wall_seconds(closed), "kind": "exit",
                "buy": (row["direction"] or "").upper() == "BUY", "pnl": row["pnl"],
            })
    return markers


def strategy_for_tickets(tickets: list[int]) -> dict[int, str]:
    if not tickets:
        return {}
    marks = ",".join("?" * len(tickets))
    with _connect() as db:
        rows = db.execute(f"SELECT ticket, strategy FROM trades WHERE ticket IN ({marks})", tickets).fetchall()
    return {row["ticket"]: row["strategy"] for row in rows}


def today_pnl(dataset: str) -> float:
    day = datetime.now(tz=timezone.utc).date()
    rows = _closed_rows(dataset)
    return round(sum(
        row["pnl"] or 0.0 for row in rows
        if (moment := parse_db_time(row["close_time"])) and moment.date() == day
    ), 2)


# ─── Strategie ────────────────────────────────────────────────────

def strategies(dataset: str) -> dict:
    rows = _closed_rows(dataset)
    # Il confronto resta sul backtest della configurazione congelata, non sull'ultimo lanciato
    latest = reference_result() or latest_result()
    from_backtest = (latest or {}).get("by_strategy", {})
    items = []
    for block in config.get_all_strategies():
        name = block["name"]
        items.append({
            "name": name,
            "settings": {key: block.get(key) for key in _STRATEGY_FIELDS if key in block},
            "live": group_stats([row for row in rows if row["strategy"] == name]),
            "backtest": from_backtest.get(name),
        })
    return {
        "dataset": dataset,
        "strategies": items,
        "backtest_run": (latest or {}).get("id"),
        "freeze": freeze_state(),
    }


def reference_result() -> Optional[dict]:
    try:
        with open(FROZEN_FILE, encoding="utf-8") as fh:
            return read_result(json.load(fh).get("reference_run", ""))
    except (OSError, ValueError):
        return None


def freeze_state() -> dict:
    """Confronta i file che definiscono il comportamento con le impronte salvate al congelamento."""
    try:
        with open(FROZEN_FILE, encoding="utf-8") as fh:
            frozen = json.load(fh)
    except (OSError, ValueError):
        return {"known": False, "unchanged": None, "changed": [], "since": None}
    changed = []
    for path, expected in frozen["files"].items():
        try:
            with open(os.path.join(ROOT, path), "rb") as fh:
                actual = hashlib.sha256(fh.read()).hexdigest()
        except OSError:
            actual = None
        if actual != expected:
            changed.append(path)
    return {"known": True, "unchanged": not changed, "changed": changed, "since": frozen.get("since")}


_TEMPLATE = '''"""
Strategia {name}: bozza creata dall'app. Non è attiva finché non viene aggiunta a
config.py e a STRATEGY_REGISTRY: vedi COME_AGGIUNGERE_STRATEGIA.md.
"""

from datetime import datetime
from typing import Optional

import pandas as pd

from strategy.base_strategy import BaseStrategy, TradeSignal


class {class_name}(BaseStrategy):

    @property
    def name(self) -> str:
        return "{name}"

    @property
    def allowed_regimes(self) -> list[str]:
        return ["trending_bull", "trending_bear"]

    def check_entry_signal(
        self,
        symbol: str,
        df_ltf: pd.DataFrame,
        df_htf: pd.DataFrame,
        regime_name: str,
        open_positions_count: int,
        current_time: datetime,
        spread_pct: float,
    ) -> Optional[TradeSignal]:
        # La logica di ingresso va scritta qui: senza, la strategia non apre trade.
        return None
'''


def create_strategy(name: str, directory: Optional[str] = None) -> str:
    """Crea solo il file: il bot lo ignora finché non viene registrato a mano."""
    if not _STRATEGY_NAME.match(name or ""):
        raise CommandError("Usa da 3 a 41 caratteri: lettere minuscole, numeri e trattini bassi, iniziando con una lettera.")
    known = {block["name"] for block in config.get_all_strategies()}
    directory = directory or os.path.join(ROOT, "strategy")
    path = os.path.join(directory, f"{name}.py")
    if name in known or os.path.exists(path):
        raise CommandError(f"Esiste già una strategia chiamata {name}.")
    class_name = "".join(part.capitalize() for part in name.split("_")) + "Strategy"
    with open(path, "x", encoding="utf-8") as fh:
        fh.write(_TEMPLATE.format(name=name, class_name=class_name))
    return os.path.relpath(path, ROOT).replace("\\", "/")


# ─── Log ──────────────────────────────────────────────────────────

def _tail_lines(path: str) -> list[str]:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - _LOG_TAIL_BYTES))
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()[1:] if len(text) >= _LOG_TAIL_BYTES else text.splitlines()


def main_logs(limit: int = 80) -> list[dict]:
    """Avvisi del bot più avvertimenti ed errori del log: il resto si legge nel file."""
    entries = []
    for line in _tail_lines(config.ALERT_LOG_FILE):
        parts = line.split(" | ", 1)
        if len(parts) == 2:
            entries.append({"time": parts[0], "level": "AVVISO", "text": parts[1]})
    for line in _tail_lines(config.LOG_FILE):
        parts = line.split(" | ", 3)
        if len(parts) == 4 and parts[1].strip() in ("WARNING", "ERROR", "CRITICAL"):
            entries.append({"time": parts[0], "level": parts[1].strip(), "text": parts[3]})
    entries.sort(key=lambda entry: entry["time"])
    return entries[-limit:][::-1]


# ─── Stato e comandi del bot ──────────────────────────────────────

def lock_is_held(path: str) -> bool:
    """Il blocco sparisce da solo se il processo muore, a differenza del battito."""
    lock = runtime.SingleInstance(path)
    try:
        if lock.acquire():
            lock.release()
            return False
    except OSError:
        return False
    return True


def status(now: Optional[float] = None) -> dict:
    now = now if now is not None else time.time()
    running = lock_is_held(config.BOT_LOCK_FILE)
    beat = runtime.read_heartbeat() if running else None
    age = now - beat["time"] if beat else None
    return {
        "running": running,
        "supervised": lock_is_held(config.SUPERVISOR_LOCK_FILE),
        "stale": age is not None and age > config.HEARTBEAT_STALE_SECONDS,
        "stopping": runtime.stop_requested(),
        "kill_switch": runtime.kill_switch_active(),
        "heartbeat_age": age,
        "paper": (beat or {}).get("paper"),
        "connected": (beat or {}).get("connected"),
        "block_reason": (beat or {}).get("block_reason"),
        "balance": (beat or {}).get("balance"),
        "equity": (beat or {}).get("equity"),
    }


def _python() -> str:
    """Con pythonw i processi figli non avrebbero una console su cui scrivere."""
    folder, name = os.path.split(sys.executable)
    return os.path.join(folder, "python.exe") if name.lower() == "pythonw.exe" else sys.executable


def start_bot(paper: bool, spawn: Callable = subprocess.Popen) -> None:
    if lock_is_held(config.BOT_LOCK_FILE) or lock_is_held(config.SUPERVISOR_LOCK_FILE):
        raise CommandError("Il bot è già attivo.")
    command = [_python(), "-m", "ops.supervisor"] + (["--paper"] if paper else [])
    # Processo indipendente: sopravvive alla chiusura dell'app
    spawn(
        command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
    )


def stop_bot() -> None:
    if not lock_is_held(config.BOT_LOCK_FILE) and not lock_is_held(config.SUPERVISOR_LOCK_FILE):
        raise CommandError("Il bot non è attivo.")
    runtime.request_stop()


def set_kill_switch(active: bool) -> None:
    runtime.set_kill_switch(active)


# ─── Backtest ─────────────────────────────────────────────────────

def _result_dirs() -> list[str]:
    try:
        names = os.listdir(config.BT_RESULTS_DIR)
    except OSError:
        return []
    return sorted(
        (n for n in names if os.path.exists(os.path.join(config.BT_RESULTS_DIR, n, "summary.json"))),
        reverse=True,
    )


def read_result(run_id: str) -> Optional[dict]:
    if run_id not in _result_dirs():
        return None
    with open(os.path.join(config.BT_RESULTS_DIR, run_id, "summary.json"), encoding="utf-8") as fh:
        return {"id": run_id, **json.load(fh)}


def latest_result() -> Optional[dict]:
    dirs = _result_dirs()
    return read_result(dirs[0]) if dirs else None


def list_results() -> list[dict]:
    items = []
    for run_id in _result_dirs():
        result = read_result(run_id)
        metrics = (result or {}).get("metrics", {})
        items.append({
            "id": run_id,
            "created_at": (result or {}).get("created_at"),
            "period": (result or {}).get("period"),
            "trades": metrics.get("trades"),
            "profit_factor": metrics.get("profit_factor"),
            "net_pnl": metrics.get("net_pnl"),
            "max_drawdown_pct": metrics.get("max_drawdown_pct"),
            "walk_forward": bool((result or {}).get("walk_forward")),
            "kind": (result or {}).get("kind", "backtest"),
            "comparison": ((result or {}).get("demo_comparison") or {}).get("counts"),
        })
    return items


class BacktestRunner:
    """Un backtest alla volta, in un processo a parte. Non scrive mai nel DB."""

    def __init__(self, spawn: Callable = subprocess.Popen, output_path: str = BACKTEST_OUTPUT):
        self._spawn = spawn
        self._output = output_path
        self._process = None
        self._started = 0.0
        self._lock = threading.Lock()

    def start(self, years: int = 3, walk_forward: bool = False, monte_carlo: bool = False,
              balance: Optional[float] = None) -> None:
        if not 1 <= years <= 10:
            raise CommandError("Scegli un periodo tra 1 e 10 anni.")
        if balance is not None and balance <= 0:
            raise CommandError("Il capitale deve essere maggiore di zero.")
        command = [_python(), "-m", "backtest.historical_runner", "--years", str(years)]
        if walk_forward:
            command.append("--walk-forward")
        if monte_carlo:
            command.append("--monte-carlo")
        if balance is not None:
            command += ["--balance", f"{balance:.2f}"]
        self._launch(command)

    def start_replay(self) -> None:
        """Rigioca la demo dal primo avvio reale e la confronta trade per trade."""
        self._launch([_python(), "-m", "backtest.demo_replay"])

    def _launch(self, command: list[str]) -> None:
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                raise CommandError("C'è già un backtest in corso.")
            directory = os.path.dirname(self._output)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(self._output, "w", encoding="utf-8") as output:
                self._process = self._spawn(
                    command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            self._started = time.time()

    def state(self) -> dict:
        process = self._process
        if process is None:
            return {"running": False, "exit_code": None, "elapsed": None, "lines": []}
        code = process.poll()
        lines = [line for line in _tail_lines(self._output) if "below threshold" not in line]
        return {
            "running": code is None,
            "exit_code": code,
            "elapsed": int(time.time() - self._started),
            "lines": lines[-12:] if code is None else lines[-4:],
        }

    def shutdown(self) -> None:
        process = self._process
        if process is not None and process.poll() is None:
            process.terminate()


# ─── Dati dal terminale MT5, in sola lettura ──────────────────────

class Mt5Feed:
    """
    Si aggancia al terminale già collegato al conto, senza login. L'API di MT5
    non regge chiamate simultanee, quindi passa tutto da un lucchetto.
    """

    TIMEFRAMES = {"M15": "TIMEFRAME_M15", "H1": "TIMEFRAME_H1", "H4": "TIMEFRAME_H4", "D1": "TIMEFRAME_D1"}
    _RETRY_SECONDS = 10

    def __init__(self, api=None):
        self._api = api
        self._lock = threading.Lock()
        self._ready = False
        self._last_try = 0.0

    def _mt5(self):
        if self._api is None:
            import MetaTrader5
            self._api = MetaTrader5
        return self._api

    def _connected(self) -> bool:
        mt5 = self._mt5()
        if self._ready and mt5.terminal_info() is not None:
            return True
        now = time.time()
        if now - self._last_try < self._RETRY_SECONDS:
            return False
        self._last_try = now
        self._ready = bool(mt5.initialize())
        return self._ready

    def account(self) -> Optional[dict]:
        with self._lock:
            if not self._connected():
                return None
            mt5, info = self._mt5(), self._mt5().account_info()
            if info is None:
                return None
            return {
                "dataset": "demo" if info.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO else "live",
                "balance": info.balance,
                "equity": info.equity,
                "currency": info.currency,
                "leverage": info.leverage,
            }

    def candles(self, symbol: str, timeframe: str, count: int = 1000) -> Optional[list[dict]]:
        if symbol not in config.SYMBOLS or timeframe not in self.TIMEFRAMES:
            raise CommandError("Simbolo o timeframe non validi.")
        from backtest.portfolio import server_to_utc

        with self._lock:
            if not self._connected():
                return None
            mt5 = self._mt5()
            rates = mt5.copy_rates_from_pos(symbol, getattr(mt5, self.TIMEFRAMES[timeframe]), 0, max(10, min(count, 5000)))
        if rates is None:
            return None
        return [
            {
                "time": rome_wall_seconds(server_to_utc(int(bar["time"]))),
                "open": float(bar["open"]), "high": float(bar["high"]),
                "low": float(bar["low"]), "close": float(bar["close"]),
            }
            for bar in rates
        ]

    def positions(self) -> Optional[list[dict]]:
        with self._lock:
            if not self._connected():
                return None
            mt5, rows = self._mt5(), self._mt5().positions_get()
        if rows is None:
            return None
        return [
            {
                "ticket": row.ticket, "symbol": row.symbol,
                "direction": "BUY" if row.type == mt5.POSITION_TYPE_BUY else "SELL",
                "volume": row.volume, "entry": row.price_open, "stop_loss": row.sl,
                "take_profit": row.tp, "profit": row.profit, "swap": row.swap,
            }
            for row in rows
        ]

    def open_terminal(self) -> None:
        with self._lock:
            if not self._connected():
                raise CommandError("Terminale MT5 non raggiungibile.")
            info = self._mt5().terminal_info()
        if info is None:
            raise CommandError("Terminale MT5 non raggiungibile.")
        # Sulla stessa installazione MT5 non apre una copia: riporta davanti quella attiva
        os.startfile(os.path.join(info.path, "terminal64.exe"))
