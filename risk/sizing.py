"""
risk/sizing.py
==============
Dimensionamento basato sulla perdita monetaria che MT5 prevede allo stop.

Regole:
  - il volume viene sempre arrotondato per difetto a volume_step;
  - volume_min non viene mai forzato: se supera il budget, il trade è rifiutato;
  - se MT5 non fornisce il dato, il trade è rifiutato (fail-closed).

Gli importi sono nella valuta del conto e non includono commissioni,
swap e slippage.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Optional

import MetaTrader5 as mt5

_EPS = 1e-9

# Stessi argomenti di mt5.order_calc_profit; il backtest passa il cambio storico
ProfitCalc = Callable[[int, str, float, float, float], Optional[float]]


@dataclass
class SizingResult:
    volume: float = 0.0
    risk_amount: float = 0.0
    rejection_reason: Optional[str] = None

    @property
    def approved(self) -> bool:
        return self.rejection_reason is None


def normalize_price(price: float, tick_size: float, digits: int) -> float:
    """Porta il prezzo al multiplo di tick più vicino."""
    if tick_size > 0:
        price = round(price / tick_size) * tick_size
    return round(price, digits)


def floor_volume(volume: float, step: float) -> float:
    """Arrotonda il volume per difetto al multiplo di step."""
    return round(math.floor(volume / step + _EPS) * step, 8)


def monetary_risk(
    symbol: str,
    is_buy: bool,
    volume: float,
    entry: float,
    stop_loss: float,
    profit_calc: Optional[ProfitCalc] = None,
) -> Optional[float]:
    """Perdita allo stop nella valuta del conto; None se non è calcolabile."""
    order_type = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL
    calc = profit_calc or mt5.order_calc_profit
    profit = calc(order_type, symbol, volume, entry, stop_loss)
    if profit is None or profit >= 0:
        return None
    return -profit


def size_position(
    symbol: str,
    is_buy: bool,
    entry: float,
    stop_loss: float,
    budget: float,
    sym_info,
    profit_calc: Optional[ProfitCalc] = None,
) -> SizingResult:
    """Massimo volume negoziabile la cui perdita allo stop rientra nel budget."""
    if budget <= 0:
        return SizingResult(rejection_reason="risk_budget_zero")
    if (is_buy and stop_loss >= entry) or (not is_buy and stop_loss <= entry):
        return SizingResult(rejection_reason="invalid_stop_side")

    step = sym_info.volume_step
    if step <= 0:
        return SizingResult(rejection_reason="invalid_volume_step")

    risk_per_lot = monetary_risk(symbol, is_buy, 1.0, entry, stop_loss, profit_calc)
    if risk_per_lot is None:
        return SizingResult(rejection_reason="order_calc_profit_unavailable")

    volume = min(
        floor_volume(budget / risk_per_lot, step),
        floor_volume(sym_info.volume_max, step),
    )

    # La verifica sul volume normalizzato è quella che decide: se il calcolo
    # per lotto non è perfettamente lineare, si scende di uno step alla volta.
    for _ in range(5):
        if volume < sym_info.volume_min - _EPS:
            break
        risk = monetary_risk(symbol, is_buy, volume, entry, stop_loss, profit_calc)
        if risk is None:
            return SizingResult(rejection_reason="order_calc_profit_unavailable")
        if risk <= budget:
            return SizingResult(volume=volume, risk_amount=risk)
        volume = round(volume - step, 8)

    min_risk = monetary_risk(symbol, is_buy, sym_info.volume_min, entry, stop_loss, profit_calc)
    if min_risk is None:
        return SizingResult(rejection_reason="order_calc_profit_unavailable")
    return SizingResult(
        rejection_reason=f"min_lot_risk_{min_risk:.2f}_over_budget_{budget:.2f}"
    )
