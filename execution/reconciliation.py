"""
execution/reconciliation.py
============================
Allinea il database dei trade allo stato reale di MT5, all'avvio e durante il loop.

  - Una riga resta OPEN finché la history MT5 non conferma la chiusura dell'intero
    volume: un deal non ancora visibile si ritenta, non si scarta.
  - Il PnL registrato è netto: profitto, commissioni, swap e fee di tutti i deal.
  - Le chiusure parziali vengono aggregate nel risultato finale.
  - Una posizione del bot assente dal DB viene adottata, così resta tracciata.
  - Se MT5 non risponde non si deduce nulla.

Ogni chiusura aggiorna una sola volta DB, tracker e contatori di rischio, nell'ordine
in cui i trade si sono chiusi, anche per quelli chiusi mentre il bot era spento.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from typing import Optional

import MetaTrader5 as mt5

from utils.logger import get_logger
from execution.broker_connector import (
    PositionSummary,
    estimate_server_offset,
    fetch_positions,
    summarize_position,
)
from ai.learning_module import LearningModule
from risk.sizing import monetary_risk

logger = get_logger(__name__)

_PENDING_LOG_INTERVAL_SECONDS = 600
_MAX_SERVER_OFFSET_SECONDS    = 14 * 3600
_MOVED_STOP_MIN_R             = 0.25

_pending_logged_at: dict[int, float] = {}   # ticket → ultimo avviso


def reconcile_trades(
    learning_mod: LearningModule,
    tracker=None,
    risk_manager=None,
    balance: float = 0.0,
) -> dict:
    """
    Riconcilia DB e MT5. Si può chiamare a ripetizione: i trade già chiusi
    non vengono più considerati.

    Returns
    -------
    dict
        reconciled, still_open, pending, adopted e available.
        available è False se MT5 non ha risposto e non è stato fatto nulla.
    """
    report = {"reconciled": 0, "still_open": 0, "pending": 0, "adopted": 0, "available": True}

    positions = fetch_positions()
    if positions is None:
        logger.warning("Riconciliazione rimandata: posizioni MT5 non disponibili")
        report["available"] = False
        return report
    open_positions = {p.ticket: p for p in positions}

    report["adopted"] = _adopt_untracked_positions(positions, learning_mod)

    closures = []
    for trade in learning_mod.get_open_trades():
        ticket = trade.get("ticket")
        if not ticket:
            continue

        position = open_positions.get(ticket)
        if position is not None:
            report["still_open"] += 1
            _record_partial_close(trade, position, learning_mod)
            continue

        summary = summarize_position(ticket)
        if summary is None or not summary.is_closed:
            report["pending"] += 1
            _log_pending(trade, summary)
            continue

        _pending_logged_at.pop(ticket, None)
        closures.append((trade, summary))

    closures.sort(key=lambda item: item[1].close_time)
    for trade, summary in closures:
        if _apply_closure(trade, summary, learning_mod, tracker, risk_manager, balance):
            report["reconciled"] += 1

    return report


def _apply_closure(
    trade: dict,
    summary: PositionSummary,
    learning_mod: LearningModule,
    tracker,
    risk_manager,
    balance: float,
) -> bool:
    net         = summary.net_profit
    r_multiple  = _net_r_multiple(trade, summary)
    exit_reason = determine_exit_reason(trade, summary)
    close_time  = _server_time_to_iso(summary.close_time, _server_offset_for(trade, summary))

    updated = learning_mod.update_closed_trade(
        ticket=summary.position_id,
        exit_price=summary.avg_exit_price,
        close_time=close_time,
        exit_reason=exit_reason,
        pnl=net,
        gross_pnl=summary.gross_profit,
        commission=summary.commission,
        swap=summary.swap,
        fee=summary.fee,
        closed_volume=summary.closed_volume,
        r_multiple=r_multiple,
        entry_price=summary.avg_entry_price,
        lot_size=summary.entry_volume,
    )
    if not updated:
        return False

    logger.info(
        "Trade chiuso: %s ticket=%d [%s] %s | netto=%.2f (lordo=%.2f comm=%.2f swap=%.2f fee=%.2f) "
        "| R=%.2f | %s | ingresso=%.5f uscita=%.5f volume=%.2f",
        summary.symbol, summary.position_id, trade.get("strategy"), trade.get("direction"),
        net, summary.gross_profit, summary.commission, summary.swap, summary.fee,
        r_multiple, exit_reason, summary.avg_entry_price, summary.avg_exit_price,
        summary.closed_volume,
    )

    if tracker is not None:
        _register_in_tracker(tracker, trade, summary, r_multiple, close_time, exit_reason, balance)
    if risk_manager is not None:
        risk_manager.update_after_trade(was_winner=net > 0)
    return True


def _record_partial_close(trade: dict, position, learning_mod: LearningModule) -> None:
    closed = round((trade.get("lot_size") or 0.0) - position.volume, 8)
    if closed <= 0 or abs(closed - (trade.get("closed_volume") or 0.0)) < 1e-8:
        return
    if learning_mod.update_partial_close(position.ticket, closed):
        logger.info(
            "Chiusura parziale: %s ticket=%d | chiusi %.2f lotti, restano %.2f",
            position.symbol, position.ticket, closed, position.volume,
        )


def _log_pending(trade: dict, summary: Optional[PositionSummary]) -> None:
    ticket = trade["ticket"]
    now    = time.monotonic()
    last   = _pending_logged_at.get(ticket)
    if last is not None and now - last < _PENDING_LOG_INTERVAL_SECONDS:
        return
    _pending_logged_at[ticket] = now
    logger.warning(
        "%s ticket=%d: non più aperto su MT5 ma %s — nuovo tentativo in corso",
        trade.get("symbol"), ticket,
        "history senza deal di ingresso" if summary is None
        else f"chiusi solo {summary.closed_volume:.2f} lotti su {summary.entry_volume:.2f}",
    )


# ---------------------------------------------------------------------------
# Posizioni non presenti nel DB
# ---------------------------------------------------------------------------

def _adopt_untracked_positions(positions: list, learning_mod: LearningModule) -> int:
    """
    Registra le posizioni del bot assenti dal DB: esito d'invio incerto,
    oppure interruzione tra l'ordine e la scrittura sul DB.
    """
    adopted = 0
    for position in positions:
        if learning_mod.has_trade(position.ticket):
            continue

        is_buy     = position.type == mt5.ORDER_TYPE_BUY
        stop_loss  = _opening_stop_loss(position)
        risk_amount = (
            monetary_risk(position.symbol, is_buy, position.volume, position.price_open, stop_loss)
            if stop_loss else None
        )

        offset    = estimate_server_offset()
        open_time = (
            _server_time_to_iso(position.time, offset) if offset is not None
            else datetime.now(tz=timezone.utc).isoformat(timespec="seconds")
        )

        row_id = learning_mod.record_trade_open(
            symbol=position.symbol,
            direction="BUY" if is_buy else "SELL",
            entry_price=position.price_open,
            sl=stop_loss,
            tp=position.tp,
            volume=position.volume,
            ticket=position.ticket,
            strategy="unknown",
            risk_amount=risk_amount,
            open_time=open_time,
            notes="Adottata dalla riconciliazione",
        )
        if row_id is not None:
            adopted += 1
            logger.warning(
                "%s ticket=%d: posizione assente dal DB, adottata (SL iniziale %.5f)",
                position.symbol, position.ticket, stop_loss,
            )
    return adopted


def _opening_stop_loss(position) -> float:
    """SL dell'ordine di apertura; se manca, quello attuale della posizione."""
    orders = mt5.history_orders_get(position=position.ticket)
    if orders:
        opening = min(orders, key=lambda o: (o.time_setup_msc, o.ticket))
        if opening.sl:
            return opening.sl
    return position.sl


# ---------------------------------------------------------------------------
# Metriche
# ---------------------------------------------------------------------------

def _net_r_multiple(trade: dict, summary: PositionSummary) -> float:
    """PnL netto diviso per il rischio monetario iniziale della posizione."""
    risk = trade.get("risk_amount")
    if not risk:
        stop_loss = trade.get("stop_loss")
        if stop_loss:
            is_buy = (trade.get("direction") or "BUY").upper() == "BUY"
            risk = monetary_risk(
                summary.symbol, is_buy, summary.entry_volume, summary.avg_entry_price, stop_loss
            )
    if not risk:
        logger.warning("ticket=%d: rischio iniziale non disponibile, R=0", summary.position_id)
        return 0.0
    return summary.net_profit / risk


def determine_exit_reason(trade: dict, summary: PositionSummary) -> str:
    """Il motivo viene dal deal di uscita, non dalla distanza del prezzo dai livelli."""
    reason = summary.close_reason
    if reason == mt5.DEAL_REASON_TP:
        return "take_profit"
    if reason == mt5.DEAL_REASON_SL:
        return "trailing_stop" if _stop_was_moved(trade, summary) else "stop_loss"
    if reason == mt5.DEAL_REASON_SO:
        return "stop_out"
    if reason == mt5.DEAL_REASON_EXPERT:
        return "bot_close"
    if reason in (mt5.DEAL_REASON_CLIENT, mt5.DEAL_REASON_MOBILE, mt5.DEAL_REASON_WEB):
        return "manual"
    return "other"


def _stop_was_moved(trade: dict, summary: PositionSummary) -> bool:
    initial_sl = trade.get("stop_loss") or 0.0
    if not initial_sl:
        return False
    initial_risk = abs(summary.avg_entry_price - initial_sl)
    is_buy       = (trade.get("direction") or "BUY").upper() == "BUY"
    improvement  = (
        summary.avg_exit_price - initial_sl if is_buy
        else initial_sl - summary.avg_exit_price
    )
    return improvement > initial_risk * _MOVED_STOP_MIN_R


# ---------------------------------------------------------------------------
# Tempi
# ---------------------------------------------------------------------------

def _server_offset_for(trade: dict, summary: PositionSummary) -> int:
    """
    Scarto tra ora del server e UTC. Il confronto tra l'apertura nel DB (UTC) e il
    deal di ingresso (ora del server) funziona anche a mercato chiuso e usa lo
    scarto valido in quel periodo. Il tick corrente è il ripiego.
    """
    try:
        opened = datetime.fromisoformat(trade.get("open_time") or "")
        if opened.tzinfo is None:
            opened = opened.replace(tzinfo=timezone.utc)
        offset = round((summary.open_time - opened.timestamp()) / 1800) * 1800
        if abs(offset) <= _MAX_SERVER_OFFSET_SECONDS:
            return offset
    except ValueError:
        pass

    offset = estimate_server_offset()
    if offset is not None:
        return offset
    logger.warning("ticket=%d: scarto dell'ora del server sconosciuto", summary.position_id)
    return 0


def _server_time_to_iso(server_time: int, offset: int) -> str:
    return datetime.fromtimestamp(server_time - offset, tz=timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Tracker
# ---------------------------------------------------------------------------

def _register_in_tracker(
    tracker,
    trade: dict,
    summary: PositionSummary,
    r_multiple: float,
    close_time: str,
    exit_reason: str,
    balance: float,
) -> None:
    # Un errore qui non deve fermare la riconciliazione: il DB è già aggiornato
    try:
        from self_improve.tracker import TradeRecord

        net = summary.net_profit
        current_balance = balance if balance > 0 else tracker.current_balance
        capital_before  = current_balance - net

        record = TradeRecord(
            trade_id=str(uuid.uuid4())[:8],
            symbol=summary.symbol,
            direction=(trade.get("direction") or "BUY").lower(),
            regime=trade.get("regime") or "unknown",
            entry_price=summary.avg_entry_price,
            exit_price=summary.avg_exit_price,
            position_size=summary.entry_volume,
            stop_loss=trade.get("stop_loss") or 0.0,
            take_profit=trade.get("take_profit") or 0.0,
            pnl=round(net, 2),
            pnl_pct=net / capital_before if capital_before > 0 else 0.0,
            r_multiple=round(r_multiple, 3),
            duration_bars=0,
            entry_time=trade.get("open_time") or "",
            exit_time=close_time,
            confidence=trade.get("confidence") or 0.0,
            trade_quality=trade.get("trade_quality") or 0.0,
            risk_score=trade.get("risk_score") or 0.0,
            trend_score=trade.get("trend_score") or 0.0,
            momentum_score=trade.get("momentum_score") or 0.0,
            volume_score=trade.get("volume_score") or 0.0,
            structure_score=trade.get("structure_score") or 0.0,
            volatility_score=trade.get("volatility_score") or 0.0,
            strategy=trade.get("strategy") or "unknown",
            was_winner=net > 0,
            exit_reason=exit_reason,
        )
        tracker.record_trade(record, current_balance)
    except Exception as exc:
        logger.error("_register_in_tracker errore: %s", exc)
