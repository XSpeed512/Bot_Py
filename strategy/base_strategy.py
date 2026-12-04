"""
strategy/base_strategy.py
==========================
Classe base astratta per tutte le strategie di trading.

Ogni strategia concreta eredita da BaseStrategy e implementa:
  - check_entry_signal() → logica specifica di ingresso
  - name → identificatore univoco (es. "pullback_trend")
  - allowed_regimes → in quali regimi la strategia è attiva

Il StrategyManager chiama check_entry_signal() su ogni strategia
abilitata per ogni simbolo, filtrando per regime e conflitti di direzione.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional
from datetime import datetime, timezone

import pandas as pd

from strategy.sessions import session_allowed
from utils.logger import get_logger

logger = get_logger(__name__)


@dataclass
class TradeSignal:
    """
    Segnale di trading prodotto da una strategia.
    Contiene tutto il necessario per aprire il trade su MT5.
    """
    # Identificazione
    symbol:        str
    strategy_name: str          # es. "trend_following", "pullback_trend"
    direction:     str          # "BUY" | "SELL"

    # Prezzi
    entry_price: float
    stop_loss:   float
    take_profit: float

    # Sizing
    volume: float

    # Contesto
    regime:       str
    atr:          float
    r_r_ratio:    float

    # Scoring
    confidence:      float
    trade_quality:   float
    risk_score:      float
    trend_score:     float = 0.0
    momentum_score:  float = 0.0
    volume_score:    float = 0.0
    structure_score: float = 0.0
    volatility_score: float = 0.0

    # Rischio nella valuta del conto (budget autorizzato / perdita prevista allo SL)
    risk_budget: float = 0.0
    risk_amount: float = 0.0

    # Ticket MT5 — impostato da main.py dopo l'esecuzione
    ticket: int = field(default=0, repr=False)


class BaseStrategy(ABC):
    """
    Classe base per tutte le strategie. Non istanziare direttamente.

    Fornisce:
      - logging standardizzato con prefisso [STRATEGY_NAME]
      - accesso a regime e MTF tramite i moduli condivisi
      - helper comuni (ATR, RSI, EMA)
    """

    def __init__(self, cfg: dict, risk_manager, tracker):
        """
        Parameters
        ----------
        cfg          : dict — output di config.build_strategy_config(STRAT_*)
        risk_manager : RiskManager — per il calcolo SL/TP/volume
        tracker      : PerformanceTracker — per confidence adattiva per-strategia
        """
        self.cfg          = cfg
        self.risk_manager = risk_manager
        self.tracker      = tracker
        self.params       = cfg.get("strategy_params", {})
        self._log         = get_logger(f"strategy.{self.name}")

    # ── Proprietà da sovrascrivere ─────────────────────────────────

    @property
    @abstractmethod
    def name(self) -> str:
        """Identificatore univoco della strategia. Es: 'pullback_trend'"""

    @property
    @abstractmethod
    def allowed_regimes(self) -> list[str]:
        """Lista dei regimi in cui la strategia è abilitata."""

    # ── Metodo principale da implementare ──────────────────────────

    @abstractmethod
    def check_entry_signal(
        self,
        symbol:     str,
        df_ltf:     pd.DataFrame,
        df_htf:     pd.DataFrame,
        regime_name: str,
        open_positions_count: int,
        current_time: datetime,
        spread_pct:  float,
    ) -> Optional[TradeSignal]:
        """
        Analizza i dati e produce un TradeSignal oppure None.

        Parameters
        ----------
        symbol               : Es. "EURUSD"
        df_ltf               : OHLCV LTF (H1)
        df_htf               : OHLCV HTF (H4)
        regime_name          : Regime corrente (es. "trending_bull")
        open_positions_count : Posizioni totali aperte (per risk check)
        current_time         : Ora UTC corrente (per session filter)
        spread_pct           : Spread corrente % (per filtro spread)
        """

    # ── Metodo di validazione regime ───────────────────────────────

    def is_regime_allowed(self, regime_name: str) -> bool:
        """Ritorna True se questa strategia deve operare nel regime corrente."""
        return regime_name in self.allowed_regimes

    # ── Confidence adattiva per-strategia ──────────────────────────

    def get_adaptive_min_confidence(self, regime: str, direction: str) -> float:
        """
        Ritorna la soglia di confidence adattata alle performance storiche
        di questa strategia in questo specifico setup (regime × direction).
        """
        base = self.cfg["scoring"]["min_confidence"]
        mult = self.tracker.setup_confidence_multiplier(
            regime=regime,
            direction=direction,
            strategy=self.name,
        )
        return base * mult

    # ── Helper comuni ──────────────────────────────────────────────

    @staticmethod
    def _atr(df: pd.DataFrame, period: int = 14) -> float:
        """ATR corrente (Wilder EMA)."""
        high  = df["high"]
        low   = df["low"]
        close = df["close"]
        tr = pd.concat([
            high - low,
            (high - close.shift()).abs(),
            (low  - close.shift()).abs(),
        ], axis=1).max(axis=1)
        return float(tr.ewm(span=period, adjust=False).mean().iloc[-1])

    @staticmethod
    def _rsi(close: pd.Series, period: int = 14) -> float:
        """RSI (Wilder EMA, no lookahead)."""
        import numpy as np
        delta = close.diff()
        gain  = delta.clip(lower=0)
        loss  = (-delta).clip(lower=0)
        avg_g = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
        avg_l = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
        rs    = avg_g / avg_l.replace(0, np.nan)
        return float((100 - 100 / (1 + rs)).iloc[-1])

    @staticmethod
    def _ema(close: pd.Series, period: int) -> float:
        """Ultimo valore EMA."""
        return float(close.ewm(span=period, adjust=False).mean().iloc[-1])

    @staticmethod
    def _bbands(close: pd.Series, period: int = 20, std: float = 2.0) -> tuple:
        """Restituisce (upper, mid, lower) dell'ultima barra."""
        mid   = close.rolling(period).mean()
        sigma = close.rolling(period).std(ddof=0)
        upper = mid + std * sigma
        lower = mid - std * sigma
        return float(upper.iloc[-1]), float(mid.iloc[-1]), float(lower.iloc[-1])

    @staticmethod
    def _session_ok(current_time: datetime, allowed: list[str]) -> bool:
        """Controlla se l'ora corrente rientra nelle sessioni abilitate dalla strategia."""
        return session_allowed(current_time, allowed)

    @staticmethod
    def _atr_series(df: pd.DataFrame, period: int = 14) -> "pd.Series":
        """Serie ATR completa (Wilder EMA) — usata per atr_avg e atr_ratio."""
        import pandas as pd
        high  = df["high"]
        low   = df["low"]
        close = df["close"]
        tr = pd.concat([
            high - low,
            (high - close.shift()).abs(),
            (low  - close.shift()).abs(),
        ], axis=1).max(axis=1)
        return tr.ewm(span=period, adjust=False).mean()

    @staticmethod
    def _adx(df: pd.DataFrame, period: int = 14) -> float:
        """ADX normalizzato [0, 100]."""
        import numpy as np
        high  = df["high"].values
        low   = df["low"].values
        close = df["close"].values
        if len(high) < period * 2 + 1:
            return 0.0
        tr = np.maximum(
            high[1:] - low[1:],
            np.maximum(np.abs(high[1:] - close[:-1]), np.abs(low[1:] - close[:-1]))
        )
        up   = high[1:] - high[:-1]
        down = low[:-1] - low[1:]
        dm_p = np.where((up > down) & (up > 0), up, 0.0)
        dm_m = np.where((down > up) & (down > 0), down, 0.0)

        def ws(x, p):
            s = np.zeros(len(x))
            s[p - 1] = np.sum(x[:p])
            for i in range(p, len(x)):
                s[i] = s[i - 1] - s[i - 1] / p + x[i]
            return s

        atr_s = ws(tr, period) / period
        dmp_s = ws(dm_p, period) / period
        dmm_s = ws(dm_m, period) / period

        with np.errstate(divide="ignore", invalid="ignore"):
            di_p = np.where(atr_s != 0, 100 * dmp_s / atr_s, 0.0)
            di_m = np.where(atr_s != 0, 100 * dmm_s / atr_s, 0.0)
            dx   = np.where((di_p + di_m) != 0,
                            100 * np.abs(di_p - di_m) / (di_p + di_m), 0.0)

        adx = ws(dx, period) / period
        return float(np.clip(adx[-1], 0.0, 100.0))