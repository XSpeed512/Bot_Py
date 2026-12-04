"""
strategy/breakout.py
=====================
Strategia 4 — Breakout

Logica:
  - Fase 1 — Compressione: BBW stretta + ATR basso per N barre consecutive
  - Fase 2 — Rottura: prezzo chiude FUORI dal range delle ultime N barre
  - Conferma: volume spike (> 2× media) + ATR in espansione (> 1.3× media)
  - SL stretto sotto/sopra il punto di rottura
  - TP largo — il breakout può correre a lungo

Regime: LOW_VOL (entra in compressione), poi si attiva quando esplode.
        Accettato anche in RANGING (range stretto = compressione).
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

import numpy as np
import pandas as pd

from strategy.base_strategy import BaseStrategy, TradeSignal
from utils.logger import get_logger

logger = get_logger(__name__)


class BreakoutStrategy(BaseStrategy):

    @property
    def name(self) -> str:
        return "breakout"

    @property
    def allowed_regimes(self) -> list[str]:
        return ["low_vol", "high_vol", "ranging"]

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

        p     = self.params
        close = df_ltf["close"]
        high  = df_ltf["high"]
        low   = df_ltf["low"]

        if len(df_ltf) < 60:
            return None

        # ── Indicatori ────────────────────────────────────────────
        atr_p       = p.get("atr_period", 14)
        atr_avg_p   = p.get("atr_avg_period", 20)
        bb_p        = p.get("bb_period", 20)

        atr_series  = self._atr_series(df_ltf, atr_p)
        atr_curr    = float(atr_series.iloc[-1])
        atr_avg     = float(atr_series.rolling(atr_avg_p).mean().iloc[-1])
        atr_ratio   = atr_curr / atr_avg if atr_avg > 0 else 1.0

        # BBW (Bollinger Band Width)
        bb_mid_series = close.rolling(bb_p).mean()
        bbw_series    = close.rolling(bb_p).std(ddof=0) * 2 / bb_mid_series
        bbw_curr      = float(bbw_series.iloc[-1])

        vol       = df_ltf["volume"]
        vol_avg   = float(vol.rolling(p.get("volume_ma_period", 20)).mean().iloc[-1])
        vol_curr  = float(vol.iloc[-1])
        vol_spike = p.get("volume_spike_multiplier", 2.0)

        lookback  = p.get("breakout_lookback_bars", 20)
        price     = float(close.iloc[-1])

        # ── 1. Compressione di volatilità precedente ──────────────
        # Si confronta con la storia dello stesso simbolo: una soglia assoluta
        # sarebbe sempre soddisfatta dal Forex e quasi mai dagli indici volatili.
        comp_bars      = p.get("compression_bars_required", 5)
        comp_threshold = float(
            bbw_series.iloc[-p.get("compression_lookback_bars", 100) - 1:-1].median()
        )

        # Controlla le ultime comp_bars (escluso la barra corrente)
        recent_bbw = bbw_series.iloc[-comp_bars - 1:-1].dropna()
        was_compressed = len(recent_bbw) >= comp_bars and bool((recent_bbw <= comp_threshold).all())

        if not was_compressed:
            self._log.debug(
                "%s [%s]: nessuna compressione recente (BBW recent=%s mediana=%.5f)",
                symbol, self.name, [f"{b:.5f}" for b in recent_bbw], comp_threshold
            )
            return None

        # ── 2. ATR in espansione (breakout in corso) ──────────────
        atr_expansion = p.get("atr_expansion_multiplier", 1.3)
        if atr_ratio < atr_expansion:
            self._log.debug("%s [%s]: ATR ratio %.2f < %.2f — no espansione",
                            symbol, self.name, atr_ratio, atr_expansion)
            return None

        # ── 3. Range delle ultime N barre ────────────────────────
        range_high = float(high.iloc[-lookback - 1:-1].max())
        range_low  = float(low.iloc[-lookback - 1:-1].min())

        # ── 4. Rottura del range confermata dalla chiusura ─────────
        require_close = p.get("require_close_outside_range", True)
        last = df_ltf.iloc[-1]

        broke_up   = price > range_high and (not require_close or last["close"] > range_high)
        broke_down = price < range_low  and (not require_close or last["close"] < range_low)

        if not (broke_up or broke_down):
            self._log.debug(
                "%s [%s]: nessuna rottura (high=%.5f low=%.5f price=%.5f)",
                symbol, self.name, range_high, range_low, price
            )
            return None

        direction_long = broke_up
        direction_str  = "BUY" if direction_long else "SELL"

        # ── 5. Volume spike alla rottura ──────────────────────────
        if vol_avg > 0 and vol_curr < vol_avg * vol_spike:
            self._log.debug(
                "%s [%s]: volume %.0f < spike %.0f (%.1f×avg)",
                symbol, self.name, vol_curr, vol_avg * vol_spike, vol_spike
            )
            return None

        # ── 6. Corpo candela largo (breakout forte) ───────────────
        o, h_bar, l_bar, c = last["open"], last["high"], last["low"], last["close"]
        body_ratio = abs(c - o) / max(h_bar - l_bar, 1e-9)
        if body_ratio < p.get("body_ratio_min", 0.5):
            self._log.debug("%s [%s]: corpo breakout troppo piccolo (%.2f)",
                            symbol, self.name, body_ratio)
            return None

        # ── 7. Fakeout check — non entrare su rottura debole ─────
        # Se la barra precedente aveva già rotto e poi è rientrata → skip
        prev = df_ltf.iloc[-2]
        if direction_long and prev["high"] > range_high and prev["close"] < range_high:
            self._log.debug("%s [%s]: fakeout precedente rilevato — skip", symbol, self.name)
            return None
        if not direction_long and prev["low"] < range_low and prev["close"] > range_low:
            self._log.debug("%s [%s]: fakeout precedente rilevato — skip", symbol, self.name)
            return None

        # ── 8. Spread ─────────────────────────────────────────────
        if spread_pct > p.get("max_spread_pct", 0.04):
            return None

        # ── 9. Sessione ───────────────────────────────────────────
        if not self._session_ok(current_time, p.get("session_filter", ["london", "new_york"])):
            return None

        # ── 10. Confidence ────────────────────────────────────────
        confidence = self._compute_confidence(
            atr_ratio, vol_curr, vol_avg, body_ratio,
            float(recent_bbw.mean()), comp_threshold
        )

        min_conf = self.get_adaptive_min_confidence(
            regime_name, "buy" if direction_long else "sell"
        )
        if confidence < min_conf:
            self._log.info("%s [%s]: confidence %.1f < %.1f — skip",
                           symbol, self.name, confidence, min_conf)
            return None

        # ── 11. Risk management ───────────────────────────────────
        from signals.scoring import Direction
        direction = Direction.LONG if direction_long else Direction.SHORT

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
            "✅ [%s] %s %s | ATR_ratio=%.2f vol_spike=%.1fx BBW=%.3f | "
            "conf=%.1f | entry=%.5f SL=%.5f TP=%.5f | %.2f lotti",
            self.name, symbol, direction_str, atr_ratio,
            vol_curr / vol_avg if vol_avg > 0 else 0,
            bbw_curr, confidence,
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
            trade_quality=round(min(100, confidence + 2), 1),
            risk_score=round(max(0, 60 - confidence * 0.4), 1),
            trend_score=0.0,
            momentum_score=round(min(100, atr_ratio * 40), 1),
            volume_score=round(min(100, vol_curr / vol_avg * 40) if vol_avg > 0 else 50, 1),
            structure_score=round(body_ratio * 100, 1),
            volatility_score=round(min(100, atr_ratio * 50), 1),
        )

    # ── Helpers ───────────────────────────────────────────────────

    def _compute_confidence(
        self, atr_ratio, vol_curr, vol_avg, body_ratio,
        recent_bbw, comp_threshold
    ) -> float:
        score = 0.0
        # ATR expansion: più esplosivo = meglio
        score += min(35, (atr_ratio - 1.0) * 25)
        # Volume spike: più alto = meglio
        if vol_avg > 0:
            score += min(30, vol_curr / vol_avg * 10)
        # Corpo candela
        score += body_ratio * 20
        # Compressione precedente: più intensa = meglio
        if comp_threshold > 0:
            score += 15 * (1 - 0.5 * min(1.0, recent_bbw / comp_threshold))
        return round(min(100, max(0, score)), 1)

    # _atr_series e _session_ok sono ereditati da BaseStrategy