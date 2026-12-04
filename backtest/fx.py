"""
backtest/fx.py
==============
Conversione nella valuta del conto col cambio dell'epoca simulata.

order_calc_profit converte col cambio di oggi, quindi lo stesso periodo darebbe
importi e volumi diversi a seconda del giorno in cui gira il backtest. Qui il
profitto è calcolato con la stessa formula del broker e col cambio di allora.
Il runner confronta la formula con order_calc_profit prima di ogni simulazione.

Il margine non passa di qui: order_calc_margin resta al cambio di oggi e decide
solo il rifiuto per margine insufficiente.
"""

from __future__ import annotations

import MetaTrader5 as mt5
import numpy as np


class HistoricalFx:

    def __init__(self, account_currency: str, rates: dict[str, tuple[np.ndarray, np.ndarray]]):
        """
        rates: valuta → (tempi di apertura delle barre in ora del server, unità di
        quella valuta per 1 unità della valuta del conto), in ordine di tempo.
        """
        self.account_currency = account_currency
        self._rates = rates

    def rate(self, currency: str, server_time: int) -> float:
        """Cambio all'apertura dell'ultima barra iniziata: mai un valore futuro."""
        if currency == self.account_currency:
            return 1.0
        if currency not in self._rates:
            raise RuntimeError(f"Cambio storico mancante per {currency}/{self.account_currency}")
        times, values = self._rates[currency]
        position = int(np.searchsorted(times, server_time, side="right")) - 1
        if position < 0:
            raise RuntimeError(f"Cambio storico di {currency} non disponibile al tempo {server_time}")
        return float(values[position])

    def profit(
        self,
        sym_info,
        order_type: int,
        volume: float,
        price_open: float,
        price_close: float,
        server_time: int,
    ) -> float:
        """Come order_calc_profit: valuta del conto, due decimali."""
        sign = 1 if order_type == mt5.ORDER_TYPE_BUY else -1
        amount = sign * (price_close - price_open) * volume * sym_info.trade_contract_size

        # Se la valuta base è quella del conto, il broker converte al prezzo di chiusura
        if sym_info.currency_profit == self.account_currency:
            rate = 1.0
        elif sym_info.currency_base == self.account_currency:
            rate = price_close
        else:
            rate = self.rate(sym_info.currency_profit, server_time)
        return round(amount / rate, 2)
