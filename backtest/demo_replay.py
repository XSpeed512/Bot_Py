"""
backtest/demo_replay.py
=======================
Rigioca la demo nel simulatore e confronta i trade uno per uno.

Il simulatore parte dal primo avvio reale della demo, con il saldo di allora e la
storia delle strategie vuota come il bot, e considera il bot acceso solo nei
periodi in cui lo era davvero (dagli avvisi di avvio e arresto). Con gli stessi
dati e la stessa logica deve aprire gli stessi trade: ogni differenza va capita.

Uso:
  python -m backtest.demo_replay
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import math
import os
import sqlite3
import sys
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

import config

_ROME = ZoneInfo("Europe/Rome")
_START = "Bot avviato | dataset "
_ENDS = ("Bot fermato", "Il bot si è fermato per un errore", "Il bot si è chiuso con codice", "Il bot non dava più segni di vita")
_PRICE_TOLERANCE = 2e-5  # Frazione del prezzo entro cui due livelli contano come uguali


def bot_sessions(lines: Iterable[str], dataset: str, now: datetime) -> list[tuple[datetime, datetime]]:
    """Periodi UTC in cui il bot ha operato davvero su quel conto; il paper mode non conta."""
    sessions, current = [], None
    for line in lines:
        stamp, _, text = line.rstrip("\n").partition(" | ")
        try:
            moment = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_ROME).astimezone(timezone.utc)
        except ValueError:
            continue
        if text.startswith(_START):
            if current is not None:
                sessions.append((current, moment))
            real = text.startswith(f"{_START}{dataset} ") and "| paper False" in text
            current = moment if real else None
        elif current is not None and text.startswith(_ENDS):
            sessions.append((current, moment))
            current = None
    if current is not None:
        sessions.append((current, now))
    return sessions


def _db_time(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    moment = datetime.fromisoformat(value)
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _hour(moment: datetime) -> datetime:
    return moment.replace(minute=0, second=0, microsecond=0)


def _live_hours(moment: datetime) -> list[datetime]:
    """
    Candele a cui può appartenere un ingresso live. L'orologio del PC può essere
    qualche secondo avanti al server: un ordine della candela delle 14 risulta 13:59.
    """
    hour = _hour(moment)
    return [hour + timedelta(hours=1)] if moment.minute >= 55 else [hour]


def _same_price(a: Optional[float], b: Optional[float]) -> bool:
    if not a or not b:
        return not a and not b
    return abs(a - b) <= max(abs(a), abs(b)) * _PRICE_TOLERANCE


def compare(sim_trades: list[dict], live_rows: list[dict]) -> dict:
    """
    Abbina i trade per simbolo, strategia, direzione e candela d'ingresso.
    Per i trade live ancora aperti si confronta solo l'ingresso.
    """
    def key(symbol, strategy, direction, moment):
        return (symbol, strategy, (direction or "").upper(), _hour(moment))

    sim_by_key = {}
    for trade in sim_trades:
        sim_by_key.setdefault(key(trade["symbol"], trade["strategy_name"], trade["direction"], trade["entry_time"]), trade)

    rows, used = [], set()
    for live in live_rows:
        opened = _db_time(live["open_time"])
        candidates = [key(live["symbol"], live["strategy"], live["direction"], hour) for hour in _live_hours(opened)]
        k = next((c for c in candidates if c in sim_by_key and c not in used), candidates[-1])
        sim = sim_by_key.get(k) if k not in used else None
        row = {
            "symbol": live["symbol"], "strategy": live["strategy"], "direction": (live["direction"] or "").upper(),
            "entry_hour": k[3].isoformat(), "ticket": live["ticket"],
            "live": {
                "entry": live["entry"], "stop_loss": live["stop_loss"], "take_profit": live["take_profit"],
                "volume": live["lot_size"], "exit_reason": live["exit_reason"], "exit_price": live["exit_price"],
                "pnl": live["pnl"], "closed": live["close_time"] is not None,
            },
            "sim": None, "differences": [], "status": "solo_live",
        }
        if sim is not None:
            used.add(k)
            row["sim"] = {
                "entry": sim["entry_price"], "stop_loss": sim["stop_loss"], "take_profit": sim["take_profit"],
                "volume": sim["volume"], "exit_reason": sim["exit_reason"], "exit_price": sim["exit_price"],
                "pnl": sim["pnl"],
            }
            diffs = []
            if not math.isclose(live["lot_size"] or 0, sim["volume"], abs_tol=1e-9):
                diffs.append("volume")
            for field, sim_field in (("stop_loss", "stop_loss"), ("take_profit", "take_profit")):
                if not _same_price(live[field], sim[sim_field]):
                    diffs.append(field)
            if live["close_time"] is not None and sim["exit_reason"] != "end_of_data":
                if (live["exit_reason"] or "") != sim["exit_reason"]:
                    diffs.append("exit_reason")
            row["differences"] = diffs
            row["status"] = "uguale" if not diffs else "diverso"
        rows.append(row)

    for k, sim in sim_by_key.items():
        if k in used:
            continue
        rows.append({
            "symbol": sim["symbol"], "strategy": sim["strategy_name"], "direction": sim["direction"].upper(),
            "entry_hour": _hour(sim["entry_time"]).isoformat(), "ticket": None, "live": None,
            "sim": {
                "entry": sim["entry_price"], "stop_loss": sim["stop_loss"], "take_profit": sim["take_profit"],
                "volume": sim["volume"], "exit_reason": sim["exit_reason"], "exit_price": sim["exit_price"],
                "pnl": sim["pnl"],
            },
            "differences": [], "status": "solo_backtest",
        })

    rows.sort(key=lambda row: row["entry_hour"])
    counts = {status: sum(1 for row in rows if row["status"] == status)
              for status in ("uguale", "diverso", "solo_live", "solo_backtest")}
    return {"counts": counts, "trades": rows}


def _live_rows(dataset: str) -> list[dict]:
    path = os.path.abspath(config.DB_PATH).replace("\\", "/")
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            "SELECT * FROM trades WHERE dataset = ? ORDER BY open_time", (dataset,)
        ).fetchall()
    finally:
        connection.close()
    return [dict(row) for row in rows]


def main() -> None:
    import MetaTrader5 as mt5
    from backtest.historical_runner import HistoricalRunner, _json_safe

    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if not mt5.initialize():
        print(f"Impossibile collegarsi a MT5: {mt5.last_error()}", file=sys.stderr)
        sys.exit(1)
    account = mt5.account_info()
    mt5.shutdown()
    if account is None:
        print("Conto MT5 non disponibile.", file=sys.stderr)
        sys.exit(1)
    dataset = "demo" if account.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO else "live"

    now = datetime.now(tz=timezone.utc)
    try:
        with open(config.ALERT_LOG_FILE, encoding="utf-8") as fh:
            sessions = bot_sessions(fh, dataset, now)
    except OSError:
        sessions = []
    if not sessions:
        print("Nessun avvio reale del bot negli avvisi: niente da rigiocare.", file=sys.stderr)
        sys.exit(1)

    live = _live_rows(dataset)
    closed_pnl = sum(row["pnl"] or 0.0 for row in live if row["close_time"] is not None)
    balance = round(account.balance - closed_pnl, 2)
    first = _hour(sessions[0][0])
    years = max(1, math.ceil((now - first).days / 365.25) + 1)

    print(f"Replay della demo dal {first:%Y-%m-%d %H:%M} UTC, {len(sessions)} sessioni, capitale iniziale {balance:.2f}", flush=True)
    runner = HistoricalRunner(years=years, initial_balance=balance, start_from=first, active_periods=sessions, verbose=False)
    summary = runner.run()

    sim_trades = [asdict(trade) for trade in runner.last_result.trades]
    comparison = compare(sim_trades, live)
    summary["kind"] = "demo_replay"
    summary["demo_comparison"] = comparison
    with open(os.path.join(summary["results_dir"], "summary.json"), "w", encoding="utf-8") as fh:
        json.dump(_json_safe(summary), fh, indent=2, ensure_ascii=False, default=str)

    counts = comparison["counts"]
    print(
        f"\nConfronto con la demo: {counts['uguale']} uguali, {counts['diverso']} diversi, "
        f"{counts['solo_live']} solo nel live, {counts['solo_backtest']} solo nel backtest"
    )
    for row in comparison["trades"]:
        note = ", ".join(row["differences"])
        print(f"  {row['entry_hour'][:16]}  {row['symbol']:<7} {row['direction']:<4} {row['strategy']:<16} {row['status']}"
              + (f" ({note})" if note else ""))
    print(f"\nRisultati: {summary['results_dir']}")


if __name__ == "__main__":
    main()
