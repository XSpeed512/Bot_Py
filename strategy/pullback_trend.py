"""
strategy/pullback_trend.py
===========================
Strategia 2 — Pullback Trend

Logica:
  - HTF (H4): EMA200 definisce la direzione del trend principale
  - LTF (H1): il prezzo deve ritracciare verso EMA20 o EMA50
  - Conferma: RSI non in ipervenduto/ipercomprato estremo (zona di pullback)
  - ADX > min_adx: il trend deve essere stabilito
  - Volume: basso nel pullback, poi espansione alla ripresa

Vantaggi rispetto a TrendFollowing pura:
  - Entra DOPO il ritracciamento, non a valori estremi di trend
  - SL più stretto (siamo vicini al supporto/resistenza)
  - R/R migliore con TP verso il precedente massimo/minimo

Regime: TRENDING_BULL / TRENDING_BEAR
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

import numpy as np
import pandas as pd

from strategy.base_strategy import BaseStrategy, TradeSignal
from utils.logger import get_logger

logger = get_logger(__name__)


class PullbackTrendStrategy(BaseStrategy):

    @property
    def name(self) -> str:
        return "pullback_trend"

    @property
    def allowed_regimes(self) -> list[str]:
        return ["trending_bull", "trending_bear"]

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

        p = self.params   # alias al blocco config strategia
        close = df_ltf["close"]
        high  = df_ltf["high"]
        low   = df_ltf["low"]

        if len(df_ltf) < 210:
            return None

        # ── Indicatori ────────────────────────────────────────────
        ema20    = self._ema(close, p.get("ema_fast", 20))
        ema50    = self._ema(close, p.get("ema_slow", 50))
        ema200   = self._ema(close, p.get("ema_trend", 200))
        rsi_val  = self._rsi(close, p.get("rsi_period", 14))
        adx_val  = self._adx(df_ltf, p.get("adx_period", 14))
        atr_val  = self._atr(df_ltf, p.get("atr_period", 14))
        price    = float(close.iloc[-1])
        vol      = df_ltf["volume"]
        vol_avg  = float(vol.rolling(p.get("volume_ma_period", 20)).mean().iloc[-1])
        vol_curr = float(vol.iloc[-1])

        # ── 1. Trend su HTF tramite EMA200 ───────────────────────
        ema200_htf = self._ema(df_htf["close"], p.get("ema_trend", 200))
        htf_price  = float(df_htf["close"].iloc[-1])
        htf_bull   = htf_price > ema200_htf
        htf_bear   = htf_price < ema200_htf

        if regime_name == "trending_bull" and not htf_bull:
            return None
        if regime_name == "trending_bear" and not htf_bear:
            return None

        # ── 2. ADX minimo — trend stabilito ──────────────────────
        if adx_val < p.get("adx_min", 25):
            self._log.debug("%s [%s]: ADX %.1f < min %.1f — trend non stabilito",
                            symbol, self.name, adx_val, p.get("adx_min", 25))
            return None

        # ── 3. EMA stack — trend LTF allineato ───────────────────
        # LONG: ema20 > ema50 > ema200
        # SHORT: ema20 < ema50 < ema200
        if regime_name == "trending_bull":
            ema_aligned = ema20 > ema50 > ema200
        else:
            ema_aligned = ema20 < ema50 < ema200

        if not ema_aligned:
            self._log.debug("%s [%s]: EMA non allineate per pullback", symbol, self.name)
            return None

        # ── 4. Prezzo vicino a EMA20 o EMA50 (pullback zone) ─────
        tolerance  = atr_val * p.get("pullback_ema_tolerance", 0.3)
        near_ema20 = abs(price - ema20) <= tolerance
        near_ema50 = abs(price - ema50) <= tolerance * 2.0  # EMA50 ha tolleranza doppia

        if not (near_ema20 or near_ema50):
            self._log.debug(
                "%s [%s]: prezzo non vicino a EMA20(%.5f) o EMA50(%.5f) — "
                "dist20=%.5f dist50=%.5f tol=%.5f",
                symbol, self.name, ema20, ema50,
                abs(price - ema20), abs(price - ema50), tolerance
            )
            return None

        # ── 5. RSI in zona di pullback (non estremo) ──────────────
        rsi_min = p.get("rsi_pullback_min", 35)
        rsi_max = p.get("rsi_pullback_max", 65)

        if regime_name == "trending_bull":
            # LONG: RSI tra 35 e 55 (ritracciamento, non crollo)
            rsi_ok = rsi_min <= rsi_val <= 55
        else:
            # SHORT: RSI tra 45 e 65 (ritracciamento al rialzo, poi ripresa ribasso)
            rsi_ok = 45 <= rsi_val <= rsi_max

        if not rsi_ok:
            self._log.debug("%s [%s]: RSI %.1f non in zona pullback [%d-%d]",
                            symbol, self.name, rsi_val, rsi_min, rsi_max)
            return None

        # ── 6. Volume basso nel pullback (non panic selling/buying) ─
        if vol_curr > vol_avg * 1.8:
            self._log.debug("%s [%s]: volume troppo alto nel pullback (%.0f vs avg %.0f)",
                            symbol, self.name, vol_curr, vol_avg)
            return None

        # ── 7. Candela di conferma (non doji) ────────────────────
        last        = df_ltf.iloc[-1]
        body_ratio  = abs(last["close"] - last["open"]) / max(last["high"] - last["low"], 1e-9)
        if body_ratio < p.get("body_ratio_min", 0.35):
            self._log.debug("%s [%s]: corpo candela troppo piccolo (%.2f)",
                            symbol, self.name, body_ratio)
            return None

        # ── 8. Spread ─────────────────────────────────────────────
        if spread_pct > p.get("max_spread_pct", 0.04):
            return None

        # ── 9. Sessione ───────────────────────────────────────────
        if not self._session_ok(current_time, p.get("session_filter", ["london", "new_york"])):
            return None

        # ── 10. Calcolo confidence ────────────────────────────────
        confidence = self._compute_confidence(
            adx_val, rsi_val, body_ratio, near_ema20, near_ema50,
            vol_curr, vol_avg, regime_name
        )

        min_conf = self.get_adaptive_min_confidence(regime_name,
                   "buy" if regime_name == "trending_bull" else "sell")
        if confidence < min_conf:
            self._log.info("%s [%s]: confidence %.1f < %.1f — skip",
                           symbol, self.name, confidence, min_conf)
            return None

        # ── 11. Risk management ───────────────────────────────────
        from signals.scoring import Direction
        direction = Direction.LONG if regime_name == "trending_bull" else Direction.SHORT

        # ATR ratio per il risk engine
        atr_series = self._atr_series(df_ltf, p.get("atr_period", 14))
        atr_avg    = float(atr_series.rolling(p.get("atr_avg_period", 50)).mean().iloc[-1])
        atr_ratio  = atr_val / atr_avg if atr_avg > 0 else 1.0

        setup = self.risk_manager.compute_trade_setup(
            symbol=symbol, direction=direction, df_ltf=df_ltf,
            confidence=confidence, atr_ratio=atr_ratio,
            open_positions=open_positions_count,
            strategy_cfg=self.cfg,
        )
        if not setup.approved:
            self._log.info("%s [%s]: risk rejected — %s",
                           symbol, self.name, setup.rejection_reason)
            return None

        self._log.info(
            "✅ [%s] %s %s | conf=%.1f | EMA=%s | RSI=%.1f | "
            "entry=%.5f SL=%.5f TP=%.5f | %.2f lotti",
            self.name, symbol, setup.direction.upper(), confidence,
            "EMA20" if near_ema20 else "EMA50", rsi_val,
            setup.entry_price, setup.stop_loss, setup.take_profit, setup.volume,
        )

        return TradeSignal(
            symbol=symbol, strategy_name=self.name,
            direction=setup.direction,
            entry_price=setup.entry_price, stop_loss=setup.stop_loss,
            take_profit=setup.take_profit, volume=setup.volume,
            risk_budget=setup.risk_budget, risk_amount=setup.risk_amount,
            regime=regime_name, atr=setup.atr, r_r_ratio=setup.r_r_ratio,
            confidence=round(confidence, 1),
            trade_quality=round(min(100, confidence + 5), 1),
            risk_score=round(max(0, 50 - adx_val * 0.5), 1),
            trend_score=round(min(100, adx_val * 2), 1),
            momentum_score=round(abs(rsi_val - 50) * 2, 1),
            volume_score=round(min(100, vol_curr / vol_avg * 50) if vol_avg > 0 else 50, 1),
            structure_score=round(body_ratio * 100, 1),
            volatility_score=round(max(0, 100 - abs(atr_ratio - 1) * 50), 1),
        )

    # ── Helpers privati ───────────────────────────────────────────

    def _compute_confidence(
        self, adx, rsi, body_ratio, near_ema20, near_ema50,
        vol_curr, vol_avg, regime
    ) -> float:
        score = 0.0
        # ADX forte = trend stabilito = buona qualità pullback
        score += min(30, adx * 0.6)
        # Vicino a EMA20 è meglio di EMA50
        score += 20 if near_ema20 else 10
        # Corpo candela
        score += body_ratio * 15
        # RSI in zona giusta
        if regime == "trending_bull":
            score += max(0, (55 - rsi) / 20 * 15)
        else:
            score += max(0, (rsi - 45) / 20 * 15)
        # Volume basso nel pullback (buon segno)
        if vol_avg > 0:
            vol_ratio = vol_curr / vol_avg
            score += max(0, (1.5 - vol_ratio) / 1.5 * 10)
        return round(min(100, max(0, score)), 1)

    # _atr_series e _session_ok sono ereditati da BaseStrategy