"""
ai/learning_module.py
======================
Trade journaling e performance analytics via SQLite.

Versione multi-strategia:
  - Aggiunta colonna `strategy` per identificare quale strategia ha generato il trade
  - Migrazione safe: i trade esistenti ricevono strategy='trend_following' (strategia originale)
  - Statistiche per-strategia via get_strategy_stats()
  - Colonna `dataset`: demo | live | backtest | out_of_sample | demo_legacy.
    demo_legacy sono i trade demo fatti con le versioni precedenti alla Fase 4
  - Tutto il resto invariato per compatibilità
"""

from __future__ import annotations

import sqlite3
import os
from datetime import datetime
from typing import Optional

import config
from utils.logger import get_logger

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Database initialisation
# ---------------------------------------------------------------------------

def initialize_database() -> None:
    """
    Crea la tabella trades se non esiste.
    Aggiunge le colonne extra del nuovo sistema se mancano (migrazione safe).
    """
    conn = _get_connection()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol      TEXT    NOT NULL,
                direction   TEXT    NOT NULL,
                entry       REAL    NOT NULL,
                stop_loss   REAL    NOT NULL,
                take_profit REAL    NOT NULL,
                lot_size    REAL    NOT NULL,
                result      TEXT    NOT NULL DEFAULT 'OPEN',
                pnl         REAL,
                risk_reward REAL,
                open_time   TEXT    NOT NULL,
                close_time  TEXT,
                ticket      INTEGER,
                notes       TEXT,
                confidence      REAL,
                trade_quality   REAL,
                risk_score      REAL,
                regime          TEXT,
                trend_score     REAL,
                momentum_score  REAL,
                volume_score    REAL,
                structure_score REAL,
                volatility_score REAL,
                exit_reason     TEXT,
                exit_price      REAL,
                strategy        TEXT DEFAULT 'trend_following',
                source          TEXT NOT NULL DEFAULT 'trading',
                backtest_run_id TEXT,
                backtest_trade_id TEXT,
                dataset         TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_symbol   ON trades(symbol)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_result   ON trades(result)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ticket   ON trades(ticket)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_strategy ON trades(strategy)")
        conn.commit()

        _migrate_add_columns(conn)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_backtest_trade_id
            ON trades(backtest_run_id, backtest_trade_id)
            WHERE source = 'backtest'
        """)
        conn.commit()
        logger.info("Database inizializzato: %s", config.DB_PATH)
    except sqlite3.Error as exc:
        logger.error("Errore inizializzazione database: %s", exc)
    finally:
        conn.close()


def _migrate_add_columns(conn: sqlite3.Connection) -> None:
    """Aggiunge le nuove colonne se non esistono già (per db preesistenti)."""
    new_cols = [
        ("confidence",       "REAL"),
        ("trade_quality",    "REAL"),
        ("risk_score",       "REAL"),
        ("regime",           "TEXT"),
        ("trend_score",      "REAL"),
        ("momentum_score",   "REAL"),
        ("volume_score",     "REAL"),
        ("structure_score",  "REAL"),
        ("volatility_score", "REAL"),
        ("exit_reason",      "TEXT"),
        ("exit_price",       "REAL"),
        # NUOVO: colonna strategia
        ("strategy",         "TEXT DEFAULT 'trend_following'"),
        ("source",           "TEXT NOT NULL DEFAULT 'trading'"),
        ("backtest_run_id",  "TEXT"),
        ("backtest_trade_id","TEXT"),
        ("risk_budget",      "REAL"),
        ("risk_amount",      "REAL"),
        ("signal_entry",     "REAL"),
        ("requested_volume", "REAL"),
        ("entry_spread",     "REAL"),
        ("gross_pnl",        "REAL"),
        ("commission",       "REAL"),
        ("swap",             "REAL"),
        ("fee",              "REAL"),
        ("closed_volume",    "REAL"),
        ("dataset",          "TEXT"),
    ]
    existing = {row[1] for row in conn.execute("PRAGMA table_info(trades)").fetchall()}
    first_dataset_migration = "dataset" not in existing
    for col_name, col_type in new_cols:
        bare_name = col_name  # nome senza DEFAULT
        if bare_name not in existing:
            try:
                conn.execute(f"ALTER TABLE trades ADD COLUMN {col_name} {col_type}")
                conn.commit()
                logger.debug("Colonna aggiunta al DB: %s", col_name)
            except sqlite3.Error:
                pass

    if first_dataset_migration:
        conn.execute("UPDATE trades SET dataset = 'backtest' WHERE source = 'backtest'")
        conn.execute("UPDATE trades SET dataset = 'demo_legacy' WHERE source = 'trading'")
    for wrong, right in config.STRATEGY_ALIASES.items():
        conn.execute("UPDATE trades SET strategy = ? WHERE strategy = ?", (right, wrong))
    conn.commit()


# ---------------------------------------------------------------------------
# Funzioni standalone (API originale invariata)
# ---------------------------------------------------------------------------

def save_trade(
    symbol: str,
    direction: str,
    entry: float,
    stop_loss: float,
    take_profit: float,
    lot_size: float,
    ticket: Optional[int] = None,
    notes: str = "",
    strategy: str = "trend_following",
) -> Optional[int]:
    conn = _get_connection()
    try:
        cursor = conn.execute(
            """
            INSERT INTO trades
                (symbol, direction, entry, stop_loss, take_profit,
                 lot_size, result, open_time, ticket, notes, strategy)
            VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?)
            """,
            (
                symbol, direction, entry, stop_loss, take_profit,
                lot_size,
                datetime.utcnow().isoformat(timespec="seconds"),
                ticket, notes, strategy,
            ),
        )
        conn.commit()
        return cursor.lastrowid
    except sqlite3.Error as exc:
        logger.error("save_trade DB error: %s", exc)
        return None
    finally:
        conn.close()


def update_trade_result(
    ticket: int,
    result: str,
    pnl: float,
    risk_reward: float,
    notes: str = "",
    exit_reason: str = "",
) -> bool:
    conn = _get_connection()
    try:
        cursor = conn.execute(
            """
            UPDATE trades
            SET result      = ?,
                pnl         = ?,
                risk_reward = ?,
                close_time  = ?,
                exit_reason = ?,
                notes       = CASE WHEN ? != '' THEN ? ELSE notes END
            WHERE ticket = ? AND result = 'OPEN'
            """,
            (
                result, pnl, risk_reward,
                datetime.utcnow().isoformat(timespec="seconds"),
                exit_reason,
                notes, notes,
                ticket,
            ),
        )
        conn.commit()
        return cursor.rowcount > 0
    except sqlite3.Error as exc:
        logger.error("update_trade_result DB error: %s", exc)
        return False
    finally:
        conn.close()


def load_trades(
    symbol: Optional[str] = None,
    result: Optional[str] = None,
    strategy: Optional[str] = None,
    limit: int = 500,
    dataset: Optional[str] = None,
) -> list[dict]:
    query  = "SELECT * FROM trades WHERE 1=1"
    params: list = []
    if symbol:
        query += " AND symbol = ?"
        params.append(symbol)
    if result:
        query += " AND result = ?"
        params.append(result)
    if strategy:
        query += " AND strategy = ?"
        params.append(strategy)
    if dataset:
        query += " AND dataset = ?"
        params.append(dataset)
    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)

    conn = _get_connection()
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]
    except sqlite3.Error as exc:
        logger.error("load_trades DB error: %s", exc)
        return []
    finally:
        conn.close()


def get_performance_stats(strategy: Optional[str] = None, dataset: Optional[str] = None) -> dict:
    """Statistiche globali o per singola strategia. Senza dataset mescola tutte le origini."""
    conn = _get_connection()
    try:
        conn.row_factory = sqlite3.Row
        where = "WHERE result != 'OPEN'"
        params = []
        if strategy:
            where += " AND strategy = ?"
            params.append(strategy)
        if dataset:
            where += " AND dataset = ?"
            params.append(dataset)

        row = conn.execute(f"""
            SELECT
                COUNT(*)                                          AS total_trades,
                SUM(CASE WHEN result = 'WIN'       THEN 1 ELSE 0 END) AS wins,
                SUM(CASE WHEN result = 'LOSS'      THEN 1 ELSE 0 END) AS losses,
                SUM(CASE WHEN result = 'BREAKEVEN' THEN 1 ELSE 0 END) AS breakevens,
                AVG(CASE WHEN result != 'OPEN' THEN risk_reward END)   AS avg_rr,
                SUM(COALESCE(pnl, 0))                                  AS total_pnl
            FROM trades {where}
        """, params).fetchone()

        total = row["total_trades"] or 0
        wins  = row["wins"]         or 0
        return {
            "total_trades": total,
            "wins":         wins,
            "losses":       row["losses"]     or 0,
            "breakevens":   row["breakevens"] or 0,
            "win_rate_pct": (wins / total * 100) if total > 0 else 0.0,
            "avg_rr":       round(row["avg_rr"]    or 0.0, 2),
            "total_pnl":    round(row["total_pnl"] or 0.0, 2),
        }
    except sqlite3.Error as exc:
        logger.error("get_performance_stats DB error: %s", exc)
        return {}
    finally:
        conn.close()


def get_all_strategy_stats(dataset: Optional[str] = None) -> dict[str, dict]:
    """Restituisce statistiche separate per ogni strategia presente nel DB."""
    conn = _get_connection()
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT DISTINCT strategy FROM trades WHERE strategy IS NOT NULL"
        ).fetchall()
        strategies = [r["strategy"] for r in rows]
    except sqlite3.Error:
        return {}
    finally:
        conn.close()

    return {s: get_performance_stats(strategy=s, dataset=dataset) for s in strategies}


# ---------------------------------------------------------------------------
# Classe LearningModule
# ---------------------------------------------------------------------------

class LearningModule:

    def __init__(self, dataset: str = "unknown"):
        self.dataset = dataset
        initialize_database()

    # ── API originale ──────────────────────────────────────────────

    def save_trade(self, *args, **kwargs):
        return save_trade(*args, **kwargs)

    def update_trade_result(self, *args, **kwargs):
        return update_trade_result(*args, **kwargs)

    def load_trades(self, *args, **kwargs):
        return load_trades(*args, **kwargs)

    def get_performance_stats(self, strategy: Optional[str] = None, dataset: Optional[str] = None) -> dict:
        return get_performance_stats(strategy=strategy, dataset=dataset)

    def get_all_strategy_stats(self, dataset: Optional[str] = None) -> dict[str, dict]:
        return get_all_strategy_stats(dataset)

    # ── Metodi per il sistema adattivo ────────────────────────────

    def record_trade_open(
        self,
        symbol: str,
        direction: str,
        entry_price: float,
        sl: float,
        tp: float,
        volume: float,
        confidence: float = 0.0,
        trade_quality: float = 0.0,
        risk_score: float = 0.0,
        regime: str = "",
        ticket: Optional[int] = None,
        trend_score: float = 0.0,
        momentum_score: float = 0.0,
        volume_score: float = 0.0,
        structure_score: float = 0.0,
        volatility_score: float = 0.0,
        strategy: str = "trend_following",   # NUOVO
        risk_budget: Optional[float] = None,
        risk_amount: Optional[float] = None,
        signal_entry: Optional[float] = None,
        requested_volume: Optional[float] = None,
        entry_spread: Optional[float] = None,
        open_time: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> Optional[int]:
        """
        Registra apertura trade con tutti i dati di scoring e il nome strategia.
        entry_price e volume sono quelli eseguiti; signal_entry e requested_volume
        quelli del segnale. stop_loss resta lo SL iniziale per tutta la vita del trade.
        """
        strategy = config.canonical_strategy_name(strategy)
        conn = _get_connection()
        try:
            cursor = conn.execute(
                """
                INSERT INTO trades
                    (symbol, direction, entry, stop_loss, take_profit, lot_size,
                     result, open_time, ticket, confidence, trade_quality,
                     risk_score, regime, trend_score, momentum_score,
                     volume_score, structure_score, volatility_score, strategy,
                     risk_budget, risk_amount, signal_entry, requested_volume,
                     entry_spread, notes, dataset)
                VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    symbol, direction.upper(), entry_price, sl, tp, volume,
                    open_time or datetime.utcnow().isoformat(timespec="seconds"),
                    ticket, confidence, trade_quality, risk_score, regime,
                    trend_score, momentum_score, volume_score,
                    structure_score, volatility_score, strategy,
                    risk_budget, risk_amount, signal_entry, requested_volume,
                    entry_spread, notes, self.dataset,
                ),
            )
            conn.commit()
            logger.info(
                "Trade aperto nel DB | %s %s [%s] conf=%.1f ticket=%s",
                symbol, direction.upper(), strategy, confidence, ticket
            )
            return cursor.lastrowid
        except sqlite3.Error as exc:
            logger.error("record_trade_open DB error: %s", exc)
            return None
        finally:
            conn.close()

    def record_backtest_trades(self, run_id: str, trades: list[dict], dataset: str = "backtest") -> int:
        """Salva trade simulati nella tabella trades, distinguendoli per origine."""
        if not trades:
            return 0

        rows = [
            (
                trade["symbol"],
                trade["direction"].upper(),
                trade["entry_price"],
                trade["stop_loss"],
                trade["take_profit"],
                trade["volume"],
                trade["result"],
                trade["pnl"],
                trade["r_multiple"],
                trade["open_time"],
                trade["close_time"],
                f"Backtest storico run {run_id}",
                trade["confidence"],
                trade["trade_quality"],
                trade["risk_score"],
                trade["regime"],
                trade["trend_score"],
                trade["momentum_score"],
                trade["volume_score"],
                trade["structure_score"],
                trade["volatility_score"],
                trade["exit_reason"],
                trade["exit_price"],
                trade["strategy"],
                run_id,
                trade["trade_id"],
                dataset,
            )
            for trade in trades
        ]

        conn = _get_connection()
        try:
            cursor = conn.executemany(
                """
                INSERT OR IGNORE INTO trades
                    (symbol, direction, entry, stop_loss, take_profit, lot_size,
                     result, pnl, risk_reward, open_time, close_time, ticket, notes,
                     confidence, trade_quality, risk_score, regime, trend_score,
                     momentum_score, volume_score, structure_score, volatility_score,
                     exit_reason, exit_price, strategy, source, backtest_run_id,
                     backtest_trade_id, dataset)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, 'backtest', ?, ?, ?)
                """,
                rows,
            )
            conn.commit()
            inserted = cursor.rowcount
            logger.info(
                "Trade backtest salvati nel DB | run=%s | inseriti=%d/%d",
                run_id, inserted, len(rows),
            )
            return inserted
        except sqlite3.Error as exc:
            conn.rollback()
            logger.error("record_backtest_trades DB error: %s", exc)
            raise
        finally:
            conn.close()

    def get_open_trade_by_symbol(self, symbol: str) -> Optional[dict]:
        """Recupera l'ultimo trade OPEN per un simbolo (qualsiasi strategia)."""
        conn = _get_connection()
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """
                SELECT * FROM trades
                WHERE symbol = ? AND result = 'OPEN'
                ORDER BY id DESC LIMIT 1
                """,
                (symbol,),
            ).fetchone()
            return dict(row) if row else None
        except sqlite3.Error as exc:
            logger.error("get_open_trade_by_symbol DB error: %s", exc)
            return None
        finally:
            conn.close()

    def get_open_trade_by_ticket(self, ticket: int) -> Optional[dict]:
        """Recupera un trade OPEN per ticket specifico."""
        conn = _get_connection()
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM trades WHERE ticket = ? AND result = 'OPEN'",
                (ticket,),
            ).fetchone()
            return dict(row) if row else None
        except sqlite3.Error as exc:
            logger.error("get_open_trade_by_ticket DB error: %s", exc)
            return None
        finally:
            conn.close()

    def has_trade(self, ticket: int) -> bool:
        """True se il ticket è nel DB. In caso di errore True: meglio non duplicare."""
        conn = _get_connection()
        try:
            row = conn.execute(
                "SELECT 1 FROM trades WHERE ticket = ? LIMIT 1", (ticket,)
            ).fetchone()
            return row is not None
        except sqlite3.Error as exc:
            logger.error("has_trade DB error: %s", exc)
            return True
        finally:
            conn.close()

    def update_partial_close(self, ticket: int, closed_volume: float) -> bool:
        """Registra il volume già chiuso di una posizione ancora aperta."""
        conn = _get_connection()
        try:
            cursor = conn.execute(
                "UPDATE trades SET closed_volume = ? WHERE ticket = ? AND result = 'OPEN'",
                (closed_volume, ticket),
            )
            conn.commit()
            return cursor.rowcount > 0
        except sqlite3.Error as exc:
            logger.error("update_partial_close DB error: %s", exc)
            return False
        finally:
            conn.close()

    def get_open_trades(self) -> list[dict]:
        """Tutti i trade OPEN — usato dalla riconciliazione all'avvio."""
        conn = _get_connection()
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM trades WHERE result = 'OPEN' ORDER BY open_time ASC"
            ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error as exc:
            logger.error("get_open_trades DB error: %s", exc)
            return []
        finally:
            conn.close()

    def get_last_trade(self, symbol: str) -> Optional[dict]:
        conn = _get_connection()
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """
                SELECT * FROM trades
                WHERE symbol = ? AND result != 'OPEN'
                ORDER BY id DESC LIMIT 1
                """,
                (symbol,),
            ).fetchone()
            if row is None:
                return None
            d = dict(row)
            if not d.get("exit_price"):
                d["exit_price"] = d.get("entry", 0.0)
            d.setdefault("exit_reason", "unknown")
            d.setdefault("duration_bars", 0)
            return d
        except sqlite3.Error as exc:
            logger.error("get_last_trade DB error: %s", exc)
            return None
        finally:
            conn.close()

    def update_closed_trade(
        self,
        ticket: int,
        exit_price: float,
        close_time: str,
        exit_reason: str = "closed_at_market",
        pnl: float = 0.0,
        gross_pnl: Optional[float] = None,
        commission: Optional[float] = None,
        swap: Optional[float] = None,
        fee: Optional[float] = None,
        closed_volume: Optional[float] = None,
        r_multiple: Optional[float] = None,
        entry_price: Optional[float] = None,
        lot_size: Optional[float] = None,
    ) -> bool:
        """
        Chiude la riga del trade. pnl è il risultato netto e risk_reward
        l'R-multiple netto, la stessa metrica salvata dal backtest.
        """
        conn = _get_connection()
        try:
            result = "WIN" if pnl > 0 else ("LOSS" if pnl < 0 else "BREAKEVEN")

            row = conn.execute(
                "SELECT entry, lot_size FROM trades WHERE ticket = ? AND result = 'OPEN'",
                (ticket,),
            ).fetchone()

            if row is None:
                logger.warning("update_closed_trade: ticket %s non trovato nel DB", ticket)
                return False

            current_entry, current_lot_size = row
            risk_reward = r_multiple if r_multiple is not None else 0.0

            cursor = conn.execute(
                """
                UPDATE trades
                SET result        = ?,
                    pnl           = ?,
                    risk_reward   = ?,
                    close_time    = ?,
                    exit_reason   = ?,
                    exit_price    = ?,
                    gross_pnl     = ?,
                    commission    = ?,
                    swap          = ?,
                    fee           = ?,
                    closed_volume = ?,
                    entry         = ?,
                    lot_size      = ?
                WHERE ticket = ? AND result = 'OPEN'
                """,
                (
                    result, pnl, risk_reward, close_time, exit_reason, exit_price,
                    gross_pnl, commission, swap, fee, closed_volume,
                    entry_price if entry_price is not None else current_entry,
                    lot_size if lot_size is not None else current_lot_size,
                    ticket,
                ),
            )
            conn.commit()

            if cursor.rowcount > 0:
                logger.info(
                    "Trade chiuso nel DB | ticket=%s result=%s pnl=%.2f R/R=%.2f",
                    ticket, result, pnl, risk_reward
                )
                return True
            else:
                logger.warning("update_closed_trade: nessun trade aggiornato per ticket %s", ticket)
                return False

        except sqlite3.Error as exc:
            logger.error("update_closed_trade DB error: %s", exc)
            return False
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Helper privato
# ---------------------------------------------------------------------------

def _get_connection() -> sqlite3.Connection:
    db_dir = os.path.dirname(config.DB_PATH)
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir, exist_ok=True)
    return sqlite3.connect(config.DB_PATH)