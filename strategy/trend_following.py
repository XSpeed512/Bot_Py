"""
strategy/trend_following.py
============================
Strategia 1 — Trend Following (strategia originale)

Logica:
  - HTF (H4): EMA50 vs EMA200 definisce la direzione del trend
  - LTF (H1): scoring multi-fattore (trend, momentum, volume, struttura, volatilità)
  - Entry: dopo conferma MTF + filtri smart (fakeout, sweep, S/R, MACD, sessione)
  - Risk: ATR-based SL/TP con Kelly fraction

Regime: TRENDING_BULL / TRENDING_BEAR
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

import pandas as pd

from strategy.base_strategy import BaseStrategy, TradeSignal
from strategy.regime import RegimeDetector
from strategy.mtf import MTFEngine, Bias
from signals.scoring import ScoringEngine, Direction
from signals.filters import EntryFilterEngine
from utils.logger import get_logger

logger = get_logger(__name__)


class TrendFollowingStrategy(BaseStrategy):

    @property
    def name(self) -> str:
        return "trend_following"

    @property
    def allowed_regimes(self) -> list[str]:
        return ["trending_bull", "trending_bear"]

    def __init__(self, cfg: dict, risk_manager, tracker):
        super().__init__(cfg, risk_manager, tracker)
        self._regime_det = RegimeDetector(cfg)
        self._mtf        = MTFEngine(cfg)
        self._scorer     = ScoringEngine(cfg)
        self._filters    = EntryFilterEngine(cfg)

    def check_entry_signal(
        self,
        symbol:              str,
        df_ltf:              pd.DataFrame,
        df_htf:              pd.DataFrame,
        regime_name:         str,
        open_positions_count: int,
        current_time:        datetime,
        spread_pct:          float,
    ) -> Optional[TradeSignal]:

        # ── MTF alignment ────────────────────────────────────────
        mtf = self._mtf.analyse(df_htf, df_ltf)
        if not mtf.aligned:
            self._log.info("%s [%s]: MTF non allineato (HTF=%s LTF=%s) — skip",
                           symbol, self.name, mtf.htf_bias.value, mtf.ltf_bias.value)
            return None

        # ── Regime dal RegimeDetector (già calcolato da StrategyManager,
        #    passiamo df_htf per coerenza)
        regime = self._regime_det.detect(df_htf)

        # ── Scoring ───────────────────────────────────────────────
        signal = self._scorer.score(df_ltf, regime, mtf)
        if not signal.is_valid:
            self._log.info("%s [%s]: no signal — %s",
                           symbol, self.name, signal.metadata.get("reason", ""))
            return None

        # Soglia adattiva per-strategia
        min_conf = self.get_adaptive_min_confidence(regime_name, signal.direction.value)
        if signal.confidence < min_conf:
            self._log.info("%s [%s]: confidence %.1f < %.1f — skip",
                           symbol, self.name, signal.confidence, min_conf)
            return None
        if signal.trade_quality < self.cfg["scoring"]["min_trade_quality"]:
            return None
        if signal.risk_score > self.cfg["scoring"]["max_risk_score"]:
            return None

        # ── Filtri entry ──────────────────────────────────────────
        flt = self._filters.apply(df_ltf, signal,
                                  current_spread_pct=spread_pct,
                                  current_time=current_time)
        if not flt.passed:
            self._log.info("%s [%s]: filtro — %s", symbol, self.name, flt.rejection_reason)
            return None

        adj_conf = signal.confidence + flt.confidence_adjustment
        if adj_conf < min_conf:
            return None

        # ── Risk ──────────────────────────────────────────────────
        from signals.scoring import Direction as D
        direction = D.LONG if mtf.htf_bias == Bias.LONG else D.SHORT

        setup = self.risk_manager.compute_trade_setup(
            symbol=symbol,
            direction=direction,
            df_ltf=df_ltf,
            confidence=adj_conf,
            atr_ratio=regime.atr_ratio,
            open_positions=open_positions_count,
            strategy_cfg=self.cfg,
        )
        if not setup.approved:
            self._log.info("%s [%s]: risk rejected — %s",
                           symbol, self.name, setup.rejection_reason)
            return None

        self._log.info(
            "✅ [%s] %s %s | conf=%.1f | entry=%.5f SL=%.5f TP=%.5f | %.2f lotti | R/R=%.2f",
            self.name, symbol, setup.direction.upper(),
            adj_conf, setup.entry_price, setup.stop_loss, setup.take_profit,
            setup.volume, setup.r_r_ratio,
        )

        return TradeSignal(
            symbol=symbol, strategy_name=self.name,
            direction=setup.direction,
            entry_price=setup.entry_price, stop_loss=setup.stop_loss,
            take_profit=setup.take_profit, volume=setup.volume,
            risk_budget=setup.risk_budget, risk_amount=setup.risk_amount,
            regime=regime_name, atr=setup.atr, r_r_ratio=setup.r_r_ratio,
            confidence=round(adj_conf, 1),
            trade_quality=round(signal.trade_quality, 1),
            risk_score=round(signal.risk_score, 1),
            trend_score=signal.trend_score, momentum_score=signal.momentum_score,
            volume_score=signal.volume_score, structure_score=signal.structure_score,
            volatility_score=signal.volatility_score,
        )