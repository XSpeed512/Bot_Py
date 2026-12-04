"""
strategy/mean_reversion.py
===========================
Strategia 3 — Mean Reversion

Logica:
  - ADX basso (< adx_max): mercato laterale confermato
  - Prezzo tocca la banda esterna di Bollinger (BB ≥ 1.8σ)
  - RSI in ipervenduto (< 25) o ipercomprato (> 75) estremo
  - Prezzo lontano dalla EMA centrale (> 2.5× ATR)
  - Entry: candela di reversal (corpo + wick nella direzione giusta)
  - TP: ritorno alla EMA50 (media del range)

Regime: RANGING
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

import numpy as np
import pandas as pd

from strategy.base_strategy import BaseStrategy, TradeSignal
from utils.logger import get_logger

logger = get_logger(__name__)


class MeanReversionStrategy(BaseStrategy):

    @property
    def name(self) -> str:
        return "mean_reversion"

    @property
    def allowed_regimes(self) -> list[str]:
        return ["ranging"]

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

        if len(df_ltf) < 100:
            return None

        # ── Indicatori ────────────────────────────────────────────
        rsi_val   = self._rsi(close, p.get("rsi_period", 14))
        adx_val   = self._adx(df_ltf, p.get("adx_period", 14))
        atr_val   = self._atr(df_ltf, p.get("atr_period", 14))
        bb_upper, bb_mid, bb_lower = self._bbands(
            close, p.get("bb_period", 20), p.get("bb_std", 2.0)
        )
        ema_mid   = self._ema(close, p.get("ema_mid", 50))
        price     = float(close.iloc[-1])
        vol       = df_ltf["volume"]
        vol_avg   = float(vol.rolling(p.get("volume_ma_period", 20)).mean().iloc[-1])
        vol_curr  = float(vol.iloc[-1])

        # ── 1. ADX basso — mercato laterale ──────────────────────
        adx_max = p.get("adx_max", 22)
        if adx_val > adx_max:
            self._log.debug("%s [%s]: ADX %.1f > max %.1f — non ranging",
                            symbol, self.name, adx_val, adx_max)
            return None

        # ── 2. RSI estremo ────────────────────────────────────────
        rsi_os = p.get("rsi_oversold", 25)
        rsi_ob = p.get("rsi_overbought", 75)

        is_oversold   = rsi_val < rsi_os
        is_overbought = rsi_val > rsi_ob

        if not (is_oversold or is_overbought):
            self._log.debug("%s [%s]: RSI %.1f non estremo (os<%d ob>%d)",
                            symbol, self.name, rsi_val, rsi_os, rsi_ob)
            return None

        direction_long = is_oversold   # LONG se ipervenduto
        direction_str  = "BUY" if direction_long else "SELL"

        # ── 3. Tocco banda Bollinger ──────────────────────────────
        bb_touch_std = p.get("bb_touch_std", 1.8)
        # Ricalcola BB con std ridotto per la verifica del tocco
        _, _, bb_lower_touch = self._bbands(close, p.get("bb_period", 20), bb_touch_std)
        bb_upper_touch, _, _ = self._bbands(close, p.get("bb_period", 20), bb_touch_std)

        if p.get("require_bb_touch", True):
            if direction_long and price > bb_lower_touch:
                self._log.debug("%s [%s]: prezzo %.5f non tocca BB lower %.5f",
                                symbol, self.name, price, bb_lower_touch)
                return None
            if not direction_long and price < bb_upper_touch:
                self._log.debug("%s [%s]: prezzo %.5f non tocca BB upper %.5f",
                                symbol, self.name, price, bb_upper_touch)
                return None

        # ── 4. Distanza dalla EMA centrale ───────────────────────
        min_dist = atr_val * p.get("max_distance_from_ema_atr", 2.5)
        dist_from_ema = abs(price - ema_mid)
        if dist_from_ema < min_dist:
            self._log.debug("%s [%s]: prezzo troppo vicino alla EMA (dist=%.5f min=%.5f)",
                            symbol, self.name, dist_from_ema, min_dist)
            return None

        # ── 5. Candela di reversal ────────────────────────────────
        last       = df_ltf.iloc[-1]
        o, h, l, c = last["open"], last["high"], last["low"], last["close"]
        total_range = h - l
        body_ratio  = abs(c - o) / max(total_range, 1e-9)

        if direction_long:
            # LONG: candela con lower wick lungo (rifiuto del basso)
            lower_wick = min(o, c) - l
            wick_ratio = lower_wick / max(total_range, 1e-9)
            reversal_ok = wick_ratio > 0.3 or (c > o and body_ratio > 0.3)
        else:
            # SHORT: candela con upper wick lungo (rifiuto dell'alto)
            upper_wick  = h - max(o, c)
            wick_ratio  = upper_wick / max(total_range, 1e-9)
            reversal_ok = wick_ratio > 0.3 or (c < o and body_ratio > 0.3)

        if not reversal_ok:
            self._log.debug("%s [%s]: nessuna candela di reversal chiara", symbol, self.name)
            return None

        # ── 6. Volume leggermente elevato (conferma del tocco) ────
        if vol_avg > 0 and vol_curr < vol_avg * 0.7:
            self._log.debug("%s [%s]: volume troppo basso al tocco BB", symbol, self.name)
            return None

        # ── 7. Spread ─────────────────────────────────────────────
        if spread_pct > p.get("max_spread_pct", 0.04):
            return None

        # ── 8. Sessione ───────────────────────────────────────────
        if not self._session_ok(current_time, p.get("session_filter", ["london", "new_york"])):
            return None

        # ── 9. Confidence ─────────────────────────────────────────
        confidence = self._compute_confidence(
            rsi_val, adx_val, dist_from_ema, atr_val,
            body_ratio, vol_curr, vol_avg, direction_long
        )

        min_conf = self.get_adaptive_min_confidence(
            regime_name, "buy" if direction_long else "sell"
        )
        if confidence < min_conf:
            self._log.info("%s [%s]: confidence %.1f < %.1f — skip",
                           symbol, self.name, confidence, min_conf)
            return None

        # ── 10. Risk management ───────────────────────────────────
        # Il TP è il ritorno alla EMA centrale: il R/R si misura su questo livello
        from signals.scoring import Direction
        direction = Direction.LONG if direction_long else Direction.SHORT

        atr_series = pd.concat([
            df_ltf["high"] - df_ltf["low"],
            (df_ltf["high"] - df_ltf["close"].shift()).abs(),
            (df_ltf["low"]  - df_ltf["close"].shift()).abs(),
        ], axis=1).max(axis=1).ewm(span=p.get("atr_period", 14), adjust=False).mean()

        atr_avg   = float(atr_series.rolling(p.get("atr_avg_period", 50)).mean().iloc[-1])
        atr_ratio = atr_val / atr_avg if atr_avg > 0 else 1.0

        setup = self.risk_manager.compute_trade_setup(
            symbol=symbol, direction=direction, df_ltf=df_ltf,
            confidence=confidence, atr_ratio=atr_ratio,
            open_positions=open_positions_count,
            strategy_cfg=self.cfg,
            target_price=ema_mid,
        )
        if not setup.approved:
            self._log.info("%s [%s]: risk rejected — %s",
                           symbol, self.name, setup.rejection_reason)
            return None

        self._log.info(
            "✅ [%s] %s %s | RSI=%.1f ADX=%.1f | conf=%.1f | "
            "entry=%.5f SL=%.5f TP=%.5f | %.2f lotti",
            self.name, symbol, direction_str, rsi_val, adx_val, confidence,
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
            trade_quality=round(min(100, confidence + 3), 1),
            risk_score=round(max(0, 40 - confidence * 0.3), 1),
            trend_score=round(max(0, 100 - adx_val * 4), 1),
            momentum_score=round(abs(rsi_val - 50) * 2, 1),
            volume_score=round(min(100, vol_curr / vol_avg * 50) if vol_avg > 0 else 50, 1),
            structure_score=round(body_ratio * 100, 1),
            volatility_score=round(max(0, 100 - abs(atr_ratio - 1) * 50), 1),
        )

    # ── Helpers ───────────────────────────────────────────────────

    def _compute_confidence(
        self, rsi, adx, dist_ema, atr, body_ratio,
        vol_curr, vol_avg, direction_long
    ) -> float:
        """
        Da 50 a 100: arrivare qui significa aver già superato tutti i filtri. Il punteggio
        grezzo sta in pratica tra 25 e 60 e da solo non raggiungerebbe mai la soglia.
        """
        score = 0.0
        # RSI più estremo = migliore probabilità di reversion
        rsi_os = self.params.get("rsi_oversold", 25)
        rsi_ob = self.params.get("rsi_overbought", 75)
        if direction_long:
            score += max(0, (rsi_os - rsi) / rsi_os * 35)
        else:
            score += max(0, (rsi - rsi_ob) / (100 - rsi_ob) * 35)
        # ADX basso = range più "puro"
        adx_max = self.params.get("adx_max", 22)
        score  += max(0, (adx_max - adx) / adx_max * 25)
        # Distanza dalla media
        dist_score = min(20, dist_ema / max(atr, 1e-9) * 6)
        score += dist_score
        # Corpo candela
        score += body_ratio * 12
        # Volume al tocco
        if vol_avg > 0:
            score += min(8, vol_curr / vol_avg * 4)
        return round(50 + min(100, max(0, score)) * 0.5, 1)

    # _session_ok è ereditato da BaseStrategy