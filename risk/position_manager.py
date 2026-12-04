"""
risk/position_manager.py
========================
Gestione automatica SL sulle posizioni aperte — Versione Multi-Strategia

Ogni posizione usa i parametri della strategia che l'ha aperta:
    - TrendFollowing:  BREAKEVEN_R=1.0, TRAILING_START_R=2.0, TRAILING_ATR_MULT=1.0
    - PullbackTrend:   BREAKEVEN_R=1.0, TRAILING_START_R=1.5, TRAILING_ATR_MULT=0.8
    - MeanReversion:   BREAKEVEN_R=0.8, TRAILING_START_R=1.2, TRAILING_ATR_MULT=0.6
    - Breakout:        BREAKEVEN_R=1.5, TRAILING_START_R=2.0, TRAILING_ATR_MULT=1.5

1R è fissato dallo SL iniziale e non cambia per tutta la vita del trade.
Lo SL corrente non può fare da riferimento: dopo il break-even coincide col
prezzo di ingresso e il rischio risulterebbe nullo.

Lo SL iniziale viene recuperato, anche dopo un riavvio, da:
    1. il DB dei trade (trades.stop_loss non viene mai modificato);
    2. l'ordine di apertura nella history MT5.
Se nessuna fonte è disponibile la posizione non viene gestita, ma resta
protetta dallo SL già presente sul broker.

Una posizione senza SL non può restare aperta: lo SL iniziale viene ripristinato
e, se non è possibile, la posizione viene chiusa.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Callable, Optional

import MetaTrader5 as mt5

import config
from execution.broker_connector import emergency_close, get_positions, modify_sl, get_price
from utils.logger import get_logger

logger = get_logger(__name__)

# Mappa nome strategia → blocco parametri config
_STRATEGY_PARAMS_MAP = {
    "trend_following": config.STRAT_TREND,
    "pullback_trend":  config.STRAT_PULLBACK,
    "mean_reversion":  config.STRAT_MEAN_REV,
    "breakout":        config.STRAT_BREAKOUT,
}

_UNKNOWN_CONTEXT_RETRY_SECONDS = 60


@dataclass(frozen=True)
class _PositionContext:
    initial_sl: float
    strategy:   str


@dataclass(frozen=True)
class SlMove:
    target:     float
    stage:      str     # "BREAK-EVEN" | "TRAILING"
    r_multiple: float


_contexts:    dict[int, _PositionContext] = {}
_retry_after: dict[int, float] = {}   # ticket → istante del prossimo tentativo
_stop_failures: dict[int, int] = {}   # ticket → ripristini dello SL falliti


def manage_positions(
    atr_map: dict[str, float],
    trade_lookup: Optional[Callable[[int], Optional[dict]]] = None,
) -> None:
    """
    Esamina ogni posizione aperta e applica break-even / trailing stop
    con i parametri della strategia che ha aperto quella posizione.

    Parameters
    ----------
    atr_map : dict[str, float]
        symbol → ATR corrente. Es: {"EURUSD": 0.00082}
    trade_lookup : callable, opzionale
        ticket → riga del DB (chiavi stop_loss, strategy) oppure None.
    """
    positions = get_positions()
    open_tickets = {pos.ticket for pos in positions}

    for ticket in set(_contexts) - open_tickets:
        del _contexts[ticket]
    for ticket in set(_retry_after) - open_tickets:
        del _retry_after[ticket]
    for ticket in set(_stop_failures) - open_tickets:
        del _stop_failures[ticket]

    for pos in positions:
        context = _resolve_context(pos, trade_lookup)
        if pos.sl == 0.0:
            _restore_stop(pos, context)
            continue
        if context is None:
            continue
        _stop_failures.pop(pos.ticket, None)
        strat_params = _STRATEGY_PARAMS_MAP.get(context.strategy, config.STRAT_TREND)
        _apply_sl_management(
            pos, atr_map.get(pos.symbol, 0.0), strat_params, context.strategy, context.initial_sl
        )


def _restore_stop(pos, context: Optional[_PositionContext]) -> None:
    """Rimette lo SL iniziale su una posizione scoperta, oppure la chiude."""
    if context is None:
        emergency_close(pos.ticket, "no_stop_loss_and_initial_stop_unknown")
        return

    is_buy = pos.type == mt5.ORDER_TYPE_BUY
    current_price = _get_current_price(pos.symbol, is_buy)
    if current_price is None:
        return

    already_hit = (
        current_price <= context.initial_sl if is_buy else current_price >= context.initial_sl
    )
    if already_hit:
        emergency_close(pos.ticket, "no_stop_loss_and_price_beyond_initial_stop")
        return

    now = time.monotonic()
    if now < _retry_after.get(pos.ticket, 0.0):
        return

    logger.critical(
        "%s ticket=%d: posizione senza SL — ripristino a %.5f",
        pos.symbol, pos.ticket, context.initial_sl,
    )
    if modify_sl(pos.ticket, context.initial_sl, pos.symbol):
        _stop_failures.pop(pos.ticket, None)
        return

    failures = _stop_failures.get(pos.ticket, 0) + 1
    _stop_failures[pos.ticket] = failures
    if failures >= config.PROTECTION_ATTEMPTS:
        emergency_close(pos.ticket, "stop_loss_restore_failed")
    else:
        _retry_after[pos.ticket] = now + config.STOP_RESTORE_RETRY_SECONDS


def _resolve_context(pos, trade_lookup) -> Optional[_PositionContext]:
    context = _contexts.get(pos.ticket)
    if context is not None:
        return context

    now = time.monotonic()
    if now < _retry_after.get(pos.ticket, 0.0):
        return None

    trade = trade_lookup(pos.ticket) if trade_lookup else None
    trade = trade or {}

    initial_sl = trade.get("stop_loss") or 0.0
    if not _is_valid_initial_sl(pos, initial_sl):
        initial_sl = _initial_sl_from_history(pos.ticket)
    if not _is_valid_initial_sl(pos, initial_sl):
        _retry_after[pos.ticket] = now + _UNKNOWN_CONTEXT_RETRY_SECONDS
        logger.warning(
            "%s ticket=%d: SL iniziale non recuperabile — break-even e trailing sospesi",
            pos.symbol, pos.ticket,
        )
        return None

    strategy = trade.get("strategy") or "trend_following"
    context = _PositionContext(initial_sl=float(initial_sl), strategy=strategy)
    _contexts[pos.ticket] = context
    return context


def _is_valid_initial_sl(pos, initial_sl: float) -> bool:
    if initial_sl <= 0:
        return False
    if pos.type == mt5.ORDER_TYPE_BUY:
        return initial_sl < pos.price_open
    return initial_sl > pos.price_open


def _initial_sl_from_history(ticket: int) -> float:
    orders = mt5.history_orders_get(position=ticket)
    if not orders:
        return 0.0
    opening_order = min(orders, key=lambda o: (o.time_setup_msc, o.ticket))
    return opening_order.sl


def compute_sl_move(
    is_buy: bool,
    price_open: float,
    initial_sl: float,
    current_sl: float,
    current_price: float,
    atr: float,
    strat_params: dict,
    sym_info,
) -> Optional[SlMove]:
    """
    Nuovo SL dovuto a break-even o trailing, oppure None se non va spostato.
    Non legge dati dal broker: la stessa regola serve il live e il backtest.
    """
    initial_risk = abs(price_open - initial_sl)
    if initial_risk == 0.0:
        return None

    profit_distance = current_price - price_open if is_buy else price_open - current_price
    r_multiple = profit_distance / initial_risk

    tick = sym_info.trade_tick_size or sym_info.point

    # ── Livelli desiderati: vince quello che protegge di più ──────
    target = None
    stage  = None
    min_move = tick

    if r_multiple >= strat_params.get("breakeven_r", 1.0):
        target, stage = price_open, "BREAK-EVEN"

    if atr > 0 and r_multiple >= strat_params.get("trailing_start_r", 2.0):
        distance  = atr * strat_params.get("trailing_atr_mult", 1.0)
        candidate = current_price - distance if is_buy else current_price + distance
        if target is None or _is_tighter(candidate, target, is_buy):
            target, stage = candidate, "TRAILING"
            min_move = max(tick, atr * config.TRAILING_MIN_STEP_ATR)

    if target is None:
        return None

    # ── Vincoli del broker ────────────────────────────────────────
    min_distance = sym_info.trade_stops_level * sym_info.point
    if is_buy:
        target = min(target, current_price - min_distance)
        target = math.floor(target / tick + 1e-9) * tick
    else:
        target = max(target, current_price + min_distance)
        target = math.ceil(target / tick - 1e-9) * tick
    target = round(target, sym_info.digits)

    if current_sl != 0.0:
        if not _is_tighter(target, current_sl, is_buy):
            return None
        if abs(target - current_sl) < min_move - tick * 1e-6:
            return None

    return SlMove(target=target, stage=stage, r_multiple=r_multiple)


def _apply_sl_management(
    pos, atr: float, strat_params: dict, strat_name: str, initial_sl: float
) -> None:
    """
    Applica break-even e trailing stop a una singola posizione
    usando i parametri specifici della sua strategia.
    """
    is_buy = pos.type == mt5.ORDER_TYPE_BUY

    current_price = _get_current_price(pos.symbol, is_buy)
    if current_price is None:
        return

    sym_info = mt5.symbol_info(pos.symbol)
    if sym_info is None:
        return

    move = compute_sl_move(
        is_buy=is_buy,
        price_open=pos.price_open,
        initial_sl=initial_sl,
        current_sl=pos.sl,
        current_price=current_price,
        atr=atr,
        strat_params=strat_params,
        sym_info=sym_info,
    )
    if move is None:
        return
    target, stage, r_multiple = move.target, move.stage, move.r_multiple

    freeze = sym_info.trade_freeze_level * sym_info.point
    if freeze > 0 and any(
        level != 0.0 and abs(current_price - level) <= freeze
        for level in (pos.sl, pos.tp)
    ):
        logger.debug("%s ticket=%d: SL/TP dentro il freeze level — skip", pos.symbol, pos.ticket)
        return

    now = time.monotonic()
    if now < _retry_after.get(pos.ticket, 0.0):
        return

    if modify_sl(pos.ticket, target, pos.symbol):
        _retry_after.pop(pos.ticket, None)
        logger.info(
            "%s [%s] | %s ticket=%d | SL %.5f → %.5f accettato (R=%.2f)",
            stage, strat_name, pos.symbol, pos.ticket, pos.sl, target, r_multiple,
        )
    else:
        _retry_after[pos.ticket] = now + config.SL_MODIFY_RETRY_SECONDS
        logger.warning(
            "%s [%s] | %s ticket=%d | SL %.5f → %.5f rifiutato, nuovo tentativo tra %ds",
            stage, strat_name, pos.symbol, pos.ticket, pos.sl, target,
            config.SL_MODIFY_RETRY_SECONDS,
        )


def _is_tighter(new_sl: float, reference_sl: float, is_buy: bool) -> bool:
    return new_sl > reference_sl if is_buy else new_sl < reference_sl


def _get_current_price(symbol: str, is_buy: bool) -> Optional[float]:
    price_info = get_price(symbol)
    if price_info is None:
        return None
    return price_info["bid"] if is_buy else price_info["ask"]
