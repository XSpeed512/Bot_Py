"""
data/market_data.py
===================
Market Data Feed — MetaTrader 5 — Versione Multi-Strategia

Cambiamenti rispetto alla versione precedente:
  - get_indicators() ora accetta un parametro opzionale `strat_params`
    che permette di calcolare EMA/RSI/ATR con i parametri della strategia
    corrente invece delle costanti globali flat.
  - Se strat_params non è passato, usa i valori di STRAT_TREND (default)
    per compatibilità con il vecchio codice.
  - Tutte le altre funzioni (get_ohlcv, get_spread_pct, account info)
    rimangono invariate — sono strategy-agnostic per definizione.
"""

from __future__ import annotations

import time

import pandas as pd
import numpy as np
from typing import Optional

import MetaTrader5 as mt5

import config
from execution.broker_connector import estimate_server_offset
from utils.logger import get_logger

logger = get_logger(__name__)


class MarketData:
    """
    Interfaccia unica per tutti i dati di mercato MT5.
    Strategy-agnostic: restituisce dati grezzi, non segnali.
    """

    def __init__(self):
        self._connected = False

    # ─── Connessione ──────────────────────────────────────────────

    def connect(self) -> bool:
        if not mt5.initialize():
            logger.error("MT5 initialize() fallito: %s", mt5.last_error())
            return False

        if config.MT5_LOGIN:
            ok = mt5.login(
                login=config.MT5_LOGIN,
                password=config.MT5_PASSWORD,
                server=config.MT5_SERVER,
            )
            if not ok:
                logger.error("MT5 login fallito: %s", mt5.last_error())
                return False

        info = mt5.account_info()
        if info is None:
            logger.error("MT5 conto non disponibile: %s", mt5.last_error())
            return False

        self._connected = True
        logger.info(
            "MT5 connesso — Account: %s | Balance: %.2f %s",
            info.login, info.balance, info.currency,
        )
        return True

    def is_connected(self) -> bool:
        """Terminale raggiungibile e collegato al server del broker."""
        terminal = mt5.terminal_info()
        return terminal is not None and bool(terminal.connected)

    def disconnect(self) -> None:
        mt5.shutdown()
        self._connected = False
        logger.info("MT5 disconnesso")

    # ─── OHLCV ────────────────────────────────────────────────────

    def get_ohlcv(
        self,
        symbol:    str,
        timeframe: int,
        limit:     int = 300,
    ) -> Optional[pd.DataFrame]:
        """
        Scarica barre OHLCV da MT5.
        Restituisce DataFrame con colonne: [timestamp, open, high, low, close, volume]
        Compatibile con tutti i moduli avanzati.
        """
        if not self._connected:
            logger.error("get_ohlcv chiamato prima di connect()")
            return None

        rates = mt5.copy_rates_from_pos(symbol, timeframe, 0, limit)
        if rates is None or len(rates) == 0:
            logger.warning("Nessun dato per %s TF=%d", symbol, timeframe)
            return None

        df = pd.DataFrame(rates)
        df["timestamp"] = pd.to_datetime(df["time"], unit="s")
        df = df.rename(columns={"tick_volume": "volume"})
        df = df[["timestamp", "open", "high", "low", "close", "volume"]]
        return df.sort_values("timestamp").reset_index(drop=True)

    def get_ohlcv_htf(self, symbol: str) -> Optional[pd.DataFrame]:
        """HTF configurato (TIMEFRAME_HTF)."""
        return self.get_ohlcv(symbol, config.TIMEFRAME_HTF, config.CANDLES_LOOKBACK_HTF)

    def get_ohlcv_ltf(self, symbol: str) -> Optional[pd.DataFrame]:
        """LTF configurato (TIMEFRAME)."""
        return self.get_ohlcv(symbol, config.TIMEFRAME, config.CANDLES_LOOKBACK)

    # ─── Spread ───────────────────────────────────────────────────

    def get_spread_pct(self, symbol: str) -> Optional[float]:
        """
        Spread corrente come % del prezzo Ask, oppure None se il dato non è affidabile.
        None non è uno spread nullo: chi lo riceve non deve aprire nuove posizioni.
        """
        tick = self._reliable_tick(symbol)
        if tick is None:
            return None
        return round((tick.ask - tick.bid) / tick.ask * 100, 5)

    def get_spread_points(self, symbol: str) -> Optional[float]:
        """Spread in punti, oppure None se il dato non è affidabile."""
        tick = self._reliable_tick(symbol)
        if tick is None:
            return None
        info = mt5.symbol_info(symbol)
        if info is None or info.point == 0:
            return None
        return (tick.ask - tick.bid) / info.point

    @staticmethod
    def _reliable_tick(symbol: str):
        """Ultimo tick del simbolo se ha prezzi validi ed è recente, altrimenti None."""
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            logger.warning("%s: tick non disponibile (%s)", symbol, mt5.last_error())
            return None
        if tick.bid <= 0 or tick.ask <= 0 or tick.ask < tick.bid:
            logger.warning("%s: prezzi non validi (bid=%s ask=%s)", symbol, tick.bid, tick.ask)
            return None

        # I tempi dei tick sono nell'ora del server
        offset = estimate_server_offset()
        if offset is None:
            logger.warning("%s: nessun tick recente, freschezza non verificabile", symbol)
            return None
        age = time.time() + offset - tick.time
        if age > config.MAX_TICK_AGE_SECONDS:
            logger.warning("%s: tick vecchio di %.0f secondi", symbol, age)
            return None
        return tick

    # ─── Account ──────────────────────────────────────────────────

    def get_account_balance(self) -> float:
        info = mt5.account_info()
        return float(info.balance) if info else 0.0

    def get_account_equity(self) -> float:
        info = mt5.account_info()
        return float(info.equity) if info else 0.0

    def get_account_snapshot(self) -> Optional[dict]:
        """Balance, equity e login in un'unica lettura; None se non disponibili."""
        info = mt5.account_info()
        if info is None:
            return None
        return {"balance": float(info.balance), "equity": float(info.equity), "login": info.login}

    def get_open_positions(self) -> list[dict]:
        """Posizioni aperte come lista di dict."""
        positions = mt5.positions_get()
        if not positions:
            return []
        return [
            {
                "ticket":     p.ticket,
                "symbol":     p.symbol,
                "type":       "long" if p.type == mt5.ORDER_TYPE_BUY else "short",
                "volume":     p.volume,
                "open_price": p.price_open,
                "sl":         p.sl,
                "tp":         p.tp,
                "profit":     p.profit,
                "magic":      p.magic,
                "comment":    p.comment,
            }
            for p in positions
        ]

    # ─── Indicatori base ──────────────────────────────────────────

    # Chiavi richieste per calcolare gli indicatori — ogni strat_params
    # passato qui deve contenerle tutte. Attualmente questa funzione viene
    # chiamata solo con STRAT_TREND (vedi main.py::_build_atr_map); le altre
    # strategie calcolano i propri indicatori internamente in strategy/*.py.
    _REQUIRED_INDICATOR_KEYS = (
        "ema_fast", "ema_slow", "atr_period", "atr_avg_period", "rsi_period"
    )

    def get_indicators(
        self,
        symbol:       str,
        strat_params: Optional[dict] = None,
    ) -> Optional[dict]:
        """
        Calcola EMA, ATR e RSI sul LTF per il simbolo dato, solo su barre chiuse:
        MT5 restituisce come ultima la barra in formazione, che qui viene scartata
        come per le strategie e come nel backtest.

        Parameters
        ----------
        strat_params : dict opzionale
            Blocco parametri della strategia (es. config.STRAT_TREND).
            Deve contenere le chiavi: ema_fast, ema_slow, atr_period,
            atr_avg_period, rsi_period. Se None, usa STRAT_TREND.

        Returns
        -------
        dict con chiavi: ema_fast, ema_slow, rsi, atr, atr_avg, close, df
        oppure None se i dati sono insufficienti o strat_params è incompleto.
        """
        p = strat_params if strat_params is not None else config.STRAT_TREND

        missing = [k for k in self._REQUIRED_INDICATOR_KEYS if k not in p]
        if missing:
            logger.error(
                "get_indicators: strat_params '%s' non contiene le chiavi %s — "
                "impossibile calcolare gli indicatori per %s",
                p.get("name", "sconosciuta"), missing, symbol,
            )
            return None

        ema_fast_p = p["ema_fast"]
        ema_slow_p = p["ema_slow"]
        atr_period = p["atr_period"]
        atr_avg_p  = p["atr_avg_period"]
        rsi_period = p["rsi_period"]

        df = self.get_ohlcv_ltf(symbol)
        if df is None:
            return None
        df = df.iloc[:-1]
        if len(df) < ema_slow_p + 10:
            return None

        close = df["close"]
        high  = df["high"]
        low   = df["low"]

        # EMA
        ema_fast = float(close.ewm(span=ema_fast_p, adjust=False).mean().iloc[-1])
        ema_slow = float(close.ewm(span=ema_slow_p, adjust=False).mean().iloc[-1])

        # ATR
        tr = pd.concat([
            high - low,
            (high - close.shift()).abs(),
            (low  - close.shift()).abs(),
        ], axis=1).max(axis=1)
        atr_series = tr.ewm(span=atr_period, adjust=False).mean()
        atr        = float(atr_series.iloc[-1])
        atr_avg    = float(atr_series.rolling(atr_avg_p).mean().iloc[-1])

        # RSI
        delta = close.diff()
        gain  = delta.clip(lower=0)
        loss  = (-delta).clip(lower=0)
        avg_g = gain.ewm(alpha=1 / rsi_period, min_periods=rsi_period, adjust=False).mean()
        avg_l = loss.ewm(alpha=1 / rsi_period, min_periods=rsi_period, adjust=False).mean()
        rs    = avg_g / avg_l.replace(0, np.nan)
        rsi   = float((100 - 100 / (1 + rs)).iloc[-1])

        return {
            "ema_fast": ema_fast,
            "ema_slow": ema_slow,
            "rsi":      rsi,
            "atr":      atr,
            "atr_avg":  atr_avg,
            "close":    float(close.iloc[-1]),
            "df":       df,
        }

    # ─── Informazioni simbolo ─────────────────────────────────────

    def get_symbol_info(self, symbol: str) -> Optional[dict]:
        info = mt5.symbol_info(symbol)
        if info is None:
            logger.warning("Symbol info non disponibile per %s", symbol)
            return None
        return {
            "point":         info.point,
            "digits":        info.digits,
            "contract_size": info.trade_contract_size,
            "volume_min":    info.volume_min,
            "volume_max":    info.volume_max,
            "volume_step":   info.volume_step,
            "spread":        info.spread,
        }

    def get_current_price(self, symbol: str) -> Optional[tuple[float, float]]:
        """Restituisce (bid, ask) correnti."""
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            return None
        return tick.bid, tick.ask