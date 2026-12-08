# Come aggiungere una nuova strategia al bot

Grazie al refactoring multi-strategia, aggiungere una nuova strategia richiede
**solo 3 passaggi** e zero modifiche ai moduli core (main.py, tracker, risk manager).

---

## Passaggio 1 — Crea il file della strategia

Crea `strategy/my_strategy.py` ereditando da `BaseStrategy`:

```python
from strategy.base_strategy import BaseStrategy, TradeSignal
from signals.scoring import Direction as D
from typing import Optional
from datetime import datetime
import pandas as pd

class MyStrategy(BaseStrategy):

    @property
    def name(self) -> str:
        return "my_strategy"   # deve corrispondere al "name" in config.py

    @property
    def allowed_regimes(self) -> list[str]:
        return ["trending_bull", "trending_bear"]   # regimi in cui opera

    def check_entry_signal(
        self,
        symbol: str,
        df_ltf: pd.DataFrame,
        df_htf: pd.DataFrame,
        regime_name: str,
        open_positions_count: int,
        current_time: datetime,
        spread_pct: float,
    ) -> Optional[TradeSignal]:

        p = self.params   # parametri dal blocco STRAT_MY in config.py

        # ── Filtro sessione (gratis da BaseStrategy) ──────────────
        if not self._session_ok(current_time, p.get("session_filter", [])):
            return None

        # ── Filtro spread ─────────────────────────────────────────
        if spread_pct > p.get("max_spread_pct", 0.05):
            return None

        # ── La tua logica di ingresso ─────────────────────────────
        close = df_ltf["close"]
        rsi   = self._rsi(close, p.get("rsi_period", 14))
        ema50 = self._ema(close, 50)
        atr   = self._atr(df_ltf, p.get("atr_period", 14))
        price = float(close.iloc[-1])

        direction = None
        if rsi < p.get("rsi_oversold", 35) and price > ema50:
            direction = D.LONG
        elif rsi > p.get("rsi_overbought", 65) and price < ema50:
            direction = D.SHORT

        if direction is None:
            return None

        # ── Confidence: calcolala tu (0-100), poi la soglia adattiva ──
        confidence = 70.0   # esempio: sostituire con il proprio punteggio
        min_conf = self.get_adaptive_min_confidence(regime_name, direction.value)
        if confidence < min_conf:
            return None

        # ── SL, TP e volume dal RiskManager: restituisce un TradeSetup ──
        setup = self.risk_manager.compute_trade_setup(
            symbol=symbol,
            direction=direction,
            df_ltf=df_ltf,
            confidence=confidence,
            atr_ratio=1.0,          # trend_following.py usa regime.atr_ratio del RegimeDetector
            open_positions=open_positions_count,
            strategy_cfg=self.cfg,
        )
        if not setup.approved:      # es. R/R sotto 1,5 o lotto minimo oltre il budget
            return None

        return TradeSignal(
            symbol=symbol, strategy_name=self.name,
            direction=setup.direction,
            entry_price=setup.entry_price, stop_loss=setup.stop_loss,
            take_profit=setup.take_profit, volume=setup.volume,
            risk_budget=setup.risk_budget, risk_amount=setup.risk_amount,
            regime=regime_name, atr=setup.atr, r_r_ratio=setup.r_r_ratio,
            confidence=round(confidence, 1),
            trade_quality=0.0, risk_score=0.0,
        )
```

Tutti gli helper `_atr`, `_rsi`, `_ema`, `_bbands`, `_adx`, `_atr_series`, `_session_ok`
sono già disponibili ereditati da `BaseStrategy`. Non riscriverli.

---

## Passaggio 2 — Aggiungi il blocco config

In `config.py`, definisci il blocco parametri e aggiungilo a `get_all_strategies()`:

```python
STRAT_MY = {
    "name":    "my_strategy",
    "enabled": True,
    "regimes": ["trending_bull", "trending_bear"],

    # Indicatori
    "rsi_period":    14,
    "rsi_oversold":  35,
    "rsi_overbought": 65,
    "atr_period":    14,
    "atr_avg_period": 50,

    # Scoring
    "min_confidence": 65,
    "min_quality":    60,
    "max_risk_score": 40,
    "score_weights": {
        "trend": 0.35, "momentum": 0.25,
        "volume": 0.20, "structure": 0.15, "volatility": 0.05,
    },

    # Risk
    "sl_atr_multiplier": 1.5,
    "tp_atr_multiplier": 3.0,
    "kelly_fraction":    0.25,
    "breakeven_r":       1.0,
    "trailing_start_r":  2.0,
    "trailing_atr_mult": 1.0,

    # Filtri
    "session_filter":  ["london", "new_york"],
    "max_spread_pct":  0.05,
    "body_ratio_min":  0.4,
    "fakeout_lookback": 5,
}

def get_all_strategies() -> list[dict]:
    _ALL_STRATEGIES = [
        STRAT_TREND,
        STRAT_PULLBACK,
        STRAT_MEAN_REV,
        STRAT_BREAKOUT,
        STRAT_MY,        # ← aggiungi qui
    ]
    return [s for s in _ALL_STRATEGIES if s.get("enabled", True)]
```

---

## Passaggio 3 — Registra la classe in StrategyManager

In `strategy/strategy_manager.py`, aggiungi una riga al `STRATEGY_REGISTRY`:

```python
STRATEGY_REGISTRY: dict[str, str] = {
    "trend_following": "strategy.trend_following.TrendFollowingStrategy",
    "pullback_trend":  "strategy.pullback_trend.PullbackTrendStrategy",
    "mean_reversion":  "strategy.mean_reversion.MeanReversionStrategy",
    "breakout":        "strategy.breakout.BreakoutStrategy",
    "my_strategy":     "strategy.my_strategy.MyStrategy",   # ← aggiungi qui
}
```

---

## Cosa succede automaticamente

- Il bot carica la strategia al prossimo avvio (o immediatamente se usi `register_strategy()` a runtime)
- Il `PerformanceTracker` traccia i trade di questa strategia **separatamente** dalle altre
- Dopo **20 trade chiusi**, il tracker può **proporre** modifiche ai parametri di questa strategia. Con `SELF_IMPROVE_MODE = "shadow"` (impostazione attuale) le proposte vengono solo confrontate e registrate, non applicate
- I setup_stats (regime × direction) sono tracciati con chiave `my_strategy|regime_direction`
- All'avvio del bot, le statistiche per-strategia vengono loggiate includendo la nuova strategia

---

## Self-improvement per-strategia

Ogni strategia si adatta da sola dopo i propri `SELF_IMPROVE_MIN_TRADES` (default: 20) trade.
I parametri adattabili sono definiti in `SELF_IMPROVE_BOUNDS` in config.py:

```python
SELF_IMPROVE_BOUNDS = {
    "min_confidence":    (55, 82),
    "rsi_oversold":      (20, 45),
    "rsi_overbought":    (55, 80),
    "sl_atr_multiplier": (0.8, 3.0),
    "tp_atr_multiplier": (1.5, 6.0),
}
```

Se vuoi bounds diversi per la tua strategia, puoi aggiungere un campo `"self_improve_bounds"`
al blocco STRAT_MY e gestirlo nel tracker (future enhancement).
