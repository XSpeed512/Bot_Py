"""
self_improve/tracker.py
=======================
Performance Tracker + Self-Improvement Engine

Two responsibilities:
  1. TRACK all performance metrics in real time
     - win rate, expectancy, profit factor, Sharpe, drawdown
     - per-setup-type breakdowns (which regime + direction works best)

  2. PROPOSE parameter changes without applying them
     - Uses Exponential Moving Average scoring per setup type
     - Adaptation rate is small (max 5% shift per cycle) for stability
     - Requires minimum trade count before any proposal
     - self_improve/adaptation.py decides whether a proposal goes live

Each dataset (demo, live) has its own state file: simulated results and results
from older versions of the bot never feed the live statistics.

Design philosophy:
  - No ML models, no external APIs
  - Pure statistical feedback loop
  - Transparent, explainable, auditable

Stored state persists across bot restarts via JSON.
"""

from __future__ import annotations
from dataclasses import dataclass, field, asdict
from typing import Optional
import json
import math
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import config

logger = logging.getLogger(__name__)


@dataclass
class TradeRecord:
    trade_id: str
    symbol: str
    direction: str
    regime: str
    entry_price: float
    exit_price: float
    position_size: float
    stop_loss: float
    take_profit: float
    pnl: float
    pnl_pct: float
    r_multiple: float          # PnL expressed as multiples of initial risk
    duration_bars: int
    entry_time: str
    exit_time: str
    confidence: float
    trade_quality: float
    risk_score: float
    strategy: str = "unknown"
    # Component scores at entry
    trend_score: float = 0.0
    momentum_score: float = 0.0
    volume_score: float = 0.0
    structure_score: float = 0.0
    volatility_score: float = 0.0
    # Outcome
    was_winner: bool = False
    exit_reason: str = "unknown"   # stop_loss | take_profit | trailing_stop | end_of_data | ...
    dataset: str = "unknown"       # demo | live | backtest


@dataclass
class SetupStats:
    """Statistics for a specific setup category (regime + direction)."""
    setup_key: str
    total_trades: int = 0
    wins: int = 0
    losses: int = 0
    total_pnl: float = 0.0
    total_r: float = 0.0         # Sum of R-multiples
    avg_win_r: float = 0.0
    avg_loss_r: float = 0.0
    ema_score: float = 50.0      # EMA-weighted quality score (0–100)
    last_updated: str = ""

    @property
    def win_rate(self) -> float:
        return self.wins / self.total_trades if self.total_trades > 0 else 0.0

    @property
    def expectancy(self) -> float:
        """Expected R per trade."""
        return self.total_r / self.total_trades if self.total_trades > 0 else 0.0


@dataclass
class PerformanceSnapshot:
    timestamp: str
    total_trades: int
    win_rate: float
    expectancy: float
    profit_factor: float
    max_drawdown: float
    current_drawdown: float
    sharpe_ratio: float
    balance: float
    peak_balance: float
    best_setup: str
    worst_setup: str


class PerformanceTracker:

    def __init__(self, cfg: dict, strategy_filter: Optional[str] = None, dataset: str = "backtest"):
        si = cfg["self_improve"]
        pf = cfg["performance"]

        self.enabled              = si["enabled"]
        self.min_trades           = si["min_trades_before_adapt"]
        self.adaptation_rate      = si["adaptation_rate"]
        self.ema_decay            = si["ema_decay"]
        self.retune_interval_h    = si["retune_interval_hours"]
        self.tunable              = si["tunable"]
        self.bounds               = si["bounds"]

        self.dataset              = dataset
        self.track_file           = pf["track_file"].format(dataset=dataset)
        self.recent_trades        = si["recent_trades"]
        self.min_new_trades       = si["min_new_trades"]
        self.min_rr               = si["min_rr"]
        self.on_multiplier_change = None  # Chiamata quando cambia il moltiplicatore di un setup
        self.min_sharpe_warn      = pf["min_sharpe_warn"]
        self.min_wr_warn          = pf["min_win_rate_warn"]
        self.max_dd_warn          = pf["max_drawdown_warn"]

        # In-memory state
        self.trades: list[TradeRecord] = []
        self.setup_stats: dict[str, SetupStats] = {}
        self.balance_curve: list[float] = []
        self.peak_balance: float = 0.0
        self.current_balance: float = 0.0
        self.last_retune_time: Optional[datetime] = None  # legacy — mantenuto per compatibilità
        # Retune time per-strategia — chiave: strategy_name o "_global"
        self._last_retune_per_strategy: dict[str, datetime] = {}

        self._load_state()

    # ─── Public API ────────────────────────────────────────────────

    def record_trade(self, trade: TradeRecord, current_balance: float) -> None:
        """Add a completed trade and update all statistics."""
        trade.dataset  = self.dataset
        trade.strategy = self._normalize_strategy(trade.strategy)
        self.trades.append(trade)
        self.balance_curve.append(current_balance)
        self.current_balance = current_balance
        self.peak_balance    = max(self.peak_balance, current_balance)

        # Update setup-level stats
        self._update_setup_stats(trade)

        # Log warnings
        self._check_performance_warnings()

        # Save state to disk
        self._save_state()

        logger.info(
            "Trade recorded: %s %s PnL=%.2f R=%.2f | WR=%.1f%% expectancy=%.3f",
            trade.direction, trade.regime,
            trade.pnl, trade.r_multiple,
            self.win_rate * 100, self.expectancy
        )

    def should_adapt(self, strategy_name: Optional[str] = None) -> bool:
        """
        Return True se è il momento di valutare una proposta di parametri.

        Se strategy_name è passato, verifica che quella specifica strategia
        abbia almeno min_trades completati — ogni strategia adatta i propri
        parametri in modo indipendente dopo i propri 20 trade.
        Se strategy_name è None, controlla il totale globale (comportamento legacy).
        """
        if not self.enabled:
            return False

        trades_to_check = self._filter_trades(strategy_name) if strategy_name else self.trades
        if len(trades_to_check) < self.min_trades:
            return False

        # Ultimo retune per questa strategia (o globale se strategy_name è None)
        retune_key = strategy_name or "_global"
        last_retune = self._last_retune_per_strategy.get(retune_key)
        if last_retune is None:
            return True
        since = last_retune.isoformat()
        if sum(1 for t in trades_to_check if t.exit_time > since) < self.min_new_trades:
            return False
        hours_since = (datetime.now(tz=timezone.utc) - last_retune).total_seconds() / 3600
        return hours_since >= self.retune_interval_h

    def mark_retuned(self, strategy_name: str) -> None:
        """Da chiamare dopo aver valutato una strategia: riparte l'attesa per la successiva."""
        self._last_retune_per_strategy[strategy_name] = datetime.now(tz=timezone.utc)
        self._save_state()

    def strategy_trades(self, strategy_name: str) -> list[TradeRecord]:
        return self._filter_trades(strategy_name)

    def propose_parameters(self, block: dict, strategy_name: str) -> dict:
        """
        Variante dei parametri suggerita dai trade recenti. Non modifica nulla:
        decide AdaptationManager, e solo dopo un confronto su dati successivi.

        Regole:
          - media per trade negativa → soglia di confidence più alta;
          - media nettamente positiva → soglia un po' più bassa;
          - media negativa e troppe uscite allo stop iniziale → stop più largo;
          - take profit raggiunto di rado → più vicino, spesso → più lontano.

        Restituisce {"params": solo i valori cambiati, "reasons": perché, "stats": su quali dati}.
        """
        recent = self._filter_trades(strategy_name)[-self.recent_trades:]
        if not recent:
            return {"params": {}, "reasons": {}, "stats": {}}

        n          = len(recent)
        expectancy = sum(t.r_multiple for t in recent) / n
        sl_share   = sum(1 for t in recent if t.exit_reason == "stop_loss") / n
        tp_share   = sum(1 for t in recent if t.exit_reason == "take_profit") / n

        targets: dict[str, float] = {}
        reasons: dict[str, str] = {}

        confidence = block.get("min_confidence")
        if confidence is not None and expectancy < 0:
            targets["min_confidence"] = confidence + 3.0
            reasons["min_confidence"] = "media per trade negativa: più selettivi"
        elif confidence is not None and expectancy > 0.3:
            targets["min_confidence"] = confidence - 1.0
            reasons["min_confidence"] = "media per trade alta: si può selezionare meno"

        sl = block.get("sl_atr_multiplier")
        if sl is not None and sl_share > 0.65 and expectancy < 0:
            targets["sl_atr_multiplier"] = sl + 0.1
            reasons["sl_atr_multiplier"] = "troppe uscite allo stop iniziale"

        tp = block.get("tp_atr_multiplier")
        if tp is not None and not block.get("tp_from_strategy"):
            if tp_share < 0.15:
                targets["tp_atr_multiplier"] = tp - 0.1
                reasons["tp_atr_multiplier"] = "take profit raggiunto di rado"
            elif tp_share > 0.40:
                targets["tp_atr_multiplier"] = tp + 0.1
                reasons["tp_atr_multiplier"] = "take profit raggiunto spesso"

        params = {
            key: self._limited_step(block[key], target, key)
            for key, target in targets.items()
        }
        params = {k: v for k, v in params.items() if abs(v - block[k]) > 1e-9}

        # Il RiskEngine rifiuterebbe ogni trade sotto questo rapporto
        if not block.get("tp_from_strategy"):
            new_tp = params.get("tp_atr_multiplier", tp)
            new_sl = params.get("sl_atr_multiplier", sl)
            if new_tp is not None and new_sl and new_tp / new_sl < self.min_rr:
                params.pop("tp_atr_multiplier", None)
                params.pop("sl_atr_multiplier", None)

        return {
            "params":  params,
            "reasons": {k: reasons[k] for k in params},
            "stats": {
                "trades":     n,
                "expectancy": round(expectancy, 3),
                "stop_share": round(sl_share, 3),
                "tp_share":   round(tp_share, 3),
            },
        }

    def get_per_strategy_stats(self) -> dict[str, dict]:
        """
        Restituisce un riepilogo statistico per ogni strategia che ha almeno 1 trade.
        Utile per logging, dashboard, e diagnostica.

        Returns
        -------
        dict  chiave = strategy_name,  valore = {
            "trades": int,
            "win_rate": float,
            "expectancy": float,     # R medio per trade
            "total_pnl": float,
            "best_setup": str,       # setup (regime×direction) migliore
            "worst_setup": str,
            "ready_to_adapt": bool,  # Ha raggiunto i 20 trade minimi
        }
        """
        all_strategy_names: set[str] = set()
        for t in self.trades:
            all_strategy_names.add(self._normalize_strategy(getattr(t, "strategy", "unknown")))

        result = {}
        for strat in sorted(all_strategy_names):
            strat_trades = self._filter_trades(strat)
            if not strat_trades:
                continue

            wins      = sum(1 for t in strat_trades if t.was_winner)
            total_r   = sum(t.r_multiple for t in strat_trades)
            total_pnl = sum(t.pnl for t in strat_trades)
            n         = len(strat_trades)

            # Setup migliore/peggiore solo per questa strategia
            strat_setups = {
                k: v for k, v in self.setup_stats.items()
                if k.startswith(f"{strat}|") and v.total_trades >= 3
            }
            best_setup  = max(strat_setups, key=lambda k: strat_setups[k].ema_score, default="—")
            worst_setup = min(strat_setups, key=lambda k: strat_setups[k].ema_score, default="—")

            result[strat] = {
                "trades":         n,
                "win_rate":       round(wins / n, 3),
                "expectancy":     round(total_r / n, 3),
                "total_pnl":      round(total_pnl, 2),
                "best_setup":     best_setup.split("|")[-1] if "|" in best_setup else best_setup,
                "worst_setup":    worst_setup.split("|")[-1] if "|" in worst_setup else worst_setup,
                "ready_to_adapt": n >= self.min_trades,
            }

        return result

    def get_snapshot(self) -> PerformanceSnapshot:
        """Return a full performance snapshot."""
        best, worst = self._best_worst_setups()
        return PerformanceSnapshot(
            timestamp=datetime.now(tz=timezone.utc).isoformat(),
            total_trades=len(self.trades),
            win_rate=self.win_rate,
            expectancy=self.expectancy,
            profit_factor=self.profit_factor,
            max_drawdown=self.max_drawdown,
            current_drawdown=self.current_drawdown,
            sharpe_ratio=self.sharpe_ratio,
            balance=self.current_balance,
            peak_balance=self.peak_balance,
            best_setup=best,
            worst_setup=worst,
        )

    def setup_confidence_multiplier(self, regime: str, direction: str, strategy: Optional[str] = None) -> float:
        """
        Returns a multiplier (0.8–1.2) for the confidence threshold
        based on how well this specific setup has performed historically.
        Better-performing setups get a slightly lower bar.
        """
        strategy_name = (strategy or "unknown").strip() or "unknown"
        direction_key = self._normalize_direction(direction)
        key = f"{strategy_name}|{regime}_{direction_key}"
        alt_key = f"{regime}_{direction_key}"
        stats = self.setup_stats.get(key) or self.setup_stats.get(alt_key)
        if stats is None or stats.total_trades < 5:
            return 1.0  # Not enough data → neutral

        ema_score = stats.ema_score  # 0–100

        # Map ema_score to multiplier: 80+ → 0.9 (easier bar), 30- → 1.15
        if ema_score >= 70:
            return 0.90
        if ema_score >= 55:
            return 0.95
        if ema_score <= 35:
            return 1.15
        if ema_score <= 45:
            return 1.08
        return 1.0

    # ─── Computed Properties ──────────────────────────────────────

    @property
    def win_rate(self) -> float:
        if not self.trades:
            return 0.0
        return sum(1 for t in self.trades if t.was_winner) / len(self.trades)

    @property
    def expectancy(self) -> float:
        """Mean R-multiple per trade."""
        if not self.trades:
            return 0.0
        return sum(t.r_multiple for t in self.trades) / len(self.trades)

    @property
    def profit_factor(self) -> float:
        gross_profit = sum(t.pnl for t in self.trades if t.pnl > 0)
        gross_loss   = abs(sum(t.pnl for t in self.trades if t.pnl < 0))
        return gross_profit / gross_loss if gross_loss > 0 else float("inf")

    @property
    def max_drawdown(self) -> float:
        """Maximum peak-to-trough drawdown as fraction."""
        if len(self.balance_curve) < 2:
            return 0.0
        peak = self.balance_curve[0]
        mdd  = 0.0
        for bal in self.balance_curve:
            peak = max(peak, bal)
            dd   = (peak - bal) / peak if peak > 0 else 0.0
            mdd  = max(mdd, dd)
        return mdd

    @property
    def current_drawdown(self) -> float:
        if self.peak_balance <= 0:
            return 0.0
        return (self.peak_balance - self.current_balance) / self.peak_balance

    @property
    def sharpe_ratio(self) -> float:
        """Annualised Sharpe ratio from R-multiples (proxy for returns)."""
        if len(self.trades) < 10:
            return 0.0
        rs = [t.r_multiple for t in self.trades]
        mean_r = sum(rs) / len(rs)
        std_r  = math.sqrt(sum((r - mean_r) ** 2 for r in rs) / len(rs))
        if std_r == 0:
            return 0.0
        # Assume ~252 trades/year as rough annualisation
        return (mean_r / std_r) * math.sqrt(252)

    # ─── Internal ─────────────────────────────────────────────────

    def _update_setup_stats(self, trade: TradeRecord) -> None:
        strategy_name = self._normalize_strategy(getattr(trade, "strategy", "unknown"))
        direction_name = self._normalize_direction(getattr(trade, "direction", "unknown"))
        key = f"{strategy_name}|{trade.regime}_{direction_name}"
        if key not in self.setup_stats:
            self.setup_stats[key] = SetupStats(setup_key=key)
        multiplier_before = self.setup_confidence_multiplier(trade.regime, direction_name, strategy_name)

        stats = self.setup_stats[key]
        stats.total_trades += 1

        if trade.was_winner:
            stats.wins += 1
            stats.avg_win_r = (
                (stats.avg_win_r * (stats.wins - 1) + trade.r_multiple) / stats.wins
            )
        else:
            stats.losses += 1
            if stats.losses > 0:
                stats.avg_loss_r = (
                    (stats.avg_loss_r * (stats.losses - 1) + abs(trade.r_multiple)) / stats.losses
                )

        stats.total_pnl += trade.pnl
        stats.total_r   += trade.r_multiple

        # EMA score: blend of win_rate and expectancy, normalised to 0–100
        trade_score = (
            60.0 * float(trade.was_winner) +    # Win/loss binary: 60 pts
            40.0 * min(1.0, max(0.0, (trade.r_multiple + 1.0) / 3.0))  # R-scaled: up to 40 pts
        )
        decay = self.ema_decay
        stats.ema_score = decay * stats.ema_score + (1 - decay) * trade_score
        stats.last_updated = datetime.now(tz=timezone.utc).isoformat()

        multiplier_after = self.setup_confidence_multiplier(trade.regime, direction_name, strategy_name)
        if multiplier_after != multiplier_before and self.on_multiplier_change:
            self.on_multiplier_change({
                "strategy":  strategy_name,
                "setup":     key,
                "from":      multiplier_before,
                "to":        multiplier_after,
                "ema_score": round(stats.ema_score, 2),
                "trades":    stats.total_trades,
            })

    @staticmethod
    def _normalize_direction(direction: str) -> str:
        if direction is None:
            return "unknown"
        normalized = str(direction).strip().lower()
        if normalized in {"buy", "long"}:
            return "long"
        if normalized in {"sell", "short"}:
            return "short"
        return normalized

    @staticmethod
    def _normalize_strategy(strategy: Optional[str]) -> str:
        if strategy is None:
            return "unknown"
        return config.canonical_strategy_name(strategy)

    def _filter_trades(self, strategy_filter: Optional[str] = None) -> list[TradeRecord]:
        if strategy_filter is None:
            return list(self.trades)
        strategy_name = self._normalize_strategy(strategy_filter)
        return [
            trade for trade in self.trades
            if self._normalize_strategy(getattr(trade, "strategy", "unknown")) == strategy_name
        ]

    def _limited_step(self, current: float, target: float, key: str) -> float:
        """Avvicina current a target di al massimo adaptation_rate, entro i limiti."""
        max_delta = abs(current) * self.adaptation_rate
        change    = max(-max_delta, min(max_delta, target - current))
        new_val   = current + change
        bounds = self.bounds.get(key)
        if bounds is not None:
            new_val = max(bounds[0], min(bounds[1], new_val))
        return round(new_val, 4)

    def _check_performance_warnings(self) -> None:
        if len(self.trades) < 20:
            return
        if self.win_rate < self.min_wr_warn:
            logger.warning("Win rate %.1f%% below threshold %.1f%%",
                           self.win_rate * 100, self.min_wr_warn * 100)
        if self.sharpe_ratio < self.min_sharpe_warn:
            logger.warning("Sharpe %.2f below threshold %.2f",
                           self.sharpe_ratio, self.min_sharpe_warn)
        if self.current_drawdown > self.max_dd_warn:
            logger.warning("Current drawdown %.2f%% above warning level %.2f%%",
                           self.current_drawdown * 100, self.max_dd_warn * 100)

    def _best_worst_setups(self) -> tuple[str, str]:
        if not self.setup_stats:
            return ("none", "none")
        items = [(k, v) for k, v in self.setup_stats.items() if v.total_trades >= 5]
        if not items:
            return ("insufficient_data", "insufficient_data")
        best  = max(items, key=lambda x: x[1].ema_score)
        worst = min(items, key=lambda x: x[1].ema_score)
        return best[0], worst[0]

    # ─── Persistence ──────────────────────────────────────────────

    def _save_state(self) -> None:
        try:
            Path(self.track_file).parent.mkdir(parents=True, exist_ok=True)
            state = {
                "dataset":         self.dataset,
                "trades":          [asdict(t) for t in self.trades[-500:]],  # Keep last 500
                "setup_stats":     {k: asdict(v) for k, v in self.setup_stats.items()},
                "balance_curve":   self.balance_curve[-1000:],
                "peak_balance":    self.peak_balance,
                "current_balance": self.current_balance,
                "last_retune":     self.last_retune_time.isoformat() if self.last_retune_time else None,
                # Per-strategy retune times
                "last_retune_per_strategy": {
                    k: v.isoformat() for k, v in self._last_retune_per_strategy.items()
                },
            }
            with open(self.track_file, "w") as f:
                json.dump(state, f, indent=2)
        except Exception as e:
            logger.error("Failed to save performance state: %s", e)

    def _load_state(self) -> None:
        if not os.path.exists(self.track_file):
            return
        try:
            with open(self.track_file) as f:
                state = json.load(f)
            if state.get("dataset", self.dataset) != self.dataset:
                logger.critical(
                    "%s contiene il dataset '%s', atteso '%s': non viene caricato",
                    self.track_file, state.get("dataset"), self.dataset,
                )
                return
            # Carica i trade — assicura campo strategy presente (retrocompatibilità 58 trade legacy)
            raw_trades = state.get("trades", [])
            self.trades = []
            for t in raw_trades:
                if "strategy" not in t or not t["strategy"]:
                    t["strategy"] = "trend_following"  # i 58 trade originali erano tutti trend
                # Assicura i campi score presenti (retrocompatibilità)
                for score_field in ("trend_score", "momentum_score", "volume_score",
                                    "structure_score", "volatility_score"):
                    t.setdefault(score_field, 0.0)
                self.trades.append(TradeRecord(**t))

            self.balance_curve   = state.get("balance_curve", [])
            self.peak_balance    = state.get("peak_balance", 0.0)
            self.current_balance = state.get("current_balance", 0.0)

            # Migrazione setup_stats: vecchie chiavi "regime_direction" → "trend_following|regime_direction"
            raw_setup = state.get("setup_stats", {})
            self.setup_stats = {}
            for k, v in raw_setup.items():
                if "|" not in k:
                    # Chiave legacy senza prefisso strategia → assumiamo trend_following
                    new_key = f"trend_following|{k}"
                    v["setup_key"] = new_key
                    logger.debug("Migrazione setup_stats: '%s' → '%s'", k, new_key)
                    self.setup_stats[new_key] = SetupStats(**v)
                else:
                    self.setup_stats[k] = SetupStats(**v)

            lt = state.get("last_retune")
            self.last_retune_time = datetime.fromisoformat(lt) if lt else None

            # Carica i retune time per-strategia
            raw_retune = state.get("last_retune_per_strategy", {})
            self._last_retune_per_strategy = {
                k: datetime.fromisoformat(v) for k, v in raw_retune.items()
            }
            logger.info("Loaded performance state: %d trades (strategie: %s)",
                        len(self.trades),
                        list({t.strategy for t in self.trades}))
        except Exception as e:
            logger.error("Failed to load performance state: %s", e)
