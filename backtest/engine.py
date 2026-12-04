"""
backtest/engine.py
==================
Validazione dei risultati del simulatore: metriche, walk-forward e Monte Carlo.

Walk-forward:
  - le finestre IS scorrono e le OOS sono contigue, così formano un'unica curva;
  - i parametri si scelgono solo su IS, e la variante scelta gira una volta su OOS;
  - gli indicatori si riscaldano sui dati precedenti alla finestra, che non vengono
    negoziati e quindi non contano nei risultati;
  - il balance prosegue da una OOS all'altra, mentre i limiti di rischio ripartono:
    un blocco manuale in una finestra non deve azzerare tutte le successive;
  - le posizioni aperte a fine finestra si chiudono al mercato;
  - la parte finale dei dati (holdout) non entra in nessuna scelta e gira una sola volta.

Monte Carlo:
  - ricampiona i trade conservando R-multiple e % di capitale rischiata di ciascuno;
  - ogni trade rischia quella % del balance del momento, non di quello iniziale;
  - rovina significa balance sotto una soglia del capitale iniziale: col rischio
    proporzionale il balance non arriva mai esattamente a zero. Il superamento del
    drawdown di kill switch è riportato a parte.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from itertools import product
import copy
import math
import random
from typing import Callable, Optional

import config

_DAYS_PER_YEAR = 365.25
_TRADING_DAYS_PER_YEAR = 252


# ─── Metriche ─────────────────────────────────────────────────────────────────

def compute_metrics(trades: list, equity_curve: list, initial_balance: float) -> dict:
    """
    Metriche di una simulazione. Il drawdown parte dal capitale iniziale, così
    contano anche le perdite prima del primo massimo.
    """
    if initial_balance <= 0:
        raise ValueError("initial_balance deve essere maggiore di zero")

    wins  = [t.pnl for t in trades if t.pnl > 0]
    losses = [t.pnl for t in trades if t.pnl < 0]
    gross_profit = sum(wins)
    gross_loss   = abs(sum(losses))
    net          = sum(t.pnl for t in trades)
    rs           = [t.r_multiple for t in trades]

    if gross_loss > 0:
        profit_factor = gross_profit / gross_loss
    else:
        profit_factor = math.inf if gross_profit > 0 else 0.0

    final_balance = initial_balance + net
    max_dd = _max_drawdown(equity_curve, initial_balance)
    years  = _years(equity_curve)
    cagr   = _cagr(initial_balance, final_balance, years)

    return {
        "trades":        len(trades),
        "win_rate":      len(wins) / len(trades) if trades else 0.0,
        "net_pnl":       round(net, 2),
        "gross_pnl":     round(sum(t.gross_pnl for t in trades), 2),
        "swap":          round(sum(t.swap for t in trades), 2),
        "commission":    round(sum(t.commission for t in trades), 2),
        "spread_cost":   round(sum(t.spread_cost for t in trades), 2),
        "slippage_cost": round(sum(t.slippage_cost for t in trades), 2),
        "profit_factor": profit_factor,
        "expectancy_r":  sum(rs) / len(rs) if rs else 0.0,
        "sqn":           _sqn(rs),
        "return_pct":    net / initial_balance * 100,
        "cagr_pct":      cagr * 100,
        "max_drawdown_pct": max_dd * 100,
        "calmar":        cagr / max_dd if max_dd > 0 else 0.0,
        "sharpe":        _daily_sharpe(equity_curve, initial_balance),
        "final_balance": round(final_balance, 2),
    }


def _sqn(rs: list[float]) -> float:
    """System Quality Number: media degli R su deviazione standard, per la radice dei trade."""
    if len(rs) < 2:
        return 0.0
    mean = sum(rs) / len(rs)
    std  = math.sqrt(sum((r - mean) ** 2 for r in rs) / (len(rs) - 1))
    return mean / std * math.sqrt(len(rs)) if std > 0 else 0.0


def _max_drawdown(equity_curve: list, initial_balance: float) -> float:
    peak = initial_balance
    worst = 0.0
    for point in equity_curve:
        low = min(point.equity_low, point.equity)
        if peak > 0:
            worst = max(worst, (peak - low) / peak)
        peak = max(peak, point.equity)
    return worst


def _years(equity_curve: list) -> float:
    if len(equity_curve) < 2:
        return 0.0
    return (equity_curve[-1].time - equity_curve[0].time).total_seconds() / 86400 / _DAYS_PER_YEAR


def _cagr(initial: float, final: float, years: float) -> float:
    if years <= 0 or final <= 0:
        return 0.0
    return (final / initial) ** (1 / years) - 1


def _daily_sharpe(equity_curve: list, initial_balance: float) -> float:
    closes: dict = {}
    for point in equity_curve:
        closes[point.time.date()] = point.equity
    if len(closes) < 2:
        return 0.0

    previous = initial_balance
    returns = []
    for equity in closes.values():
        if previous > 0:
            returns.append(equity / previous - 1)
        previous = equity

    mean = sum(returns) / len(returns)
    std  = math.sqrt(sum((r - mean) ** 2 for r in returns) / len(returns))
    return mean / std * math.sqrt(_TRADING_DAYS_PER_YEAR) if std > 0 else 0.0


# ─── Walk-forward ─────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Window:
    fold:      int
    is_start:  int
    is_end:    int
    oos_start: int
    oos_end:   int


@dataclass
class FoldResult:
    window:      Window
    params:      dict
    is_metrics:  dict
    oos_metrics: dict
    overfit_score: float


@dataclass
class WalkForwardResult:
    folds:           list[FoldResult]
    oos_trades:      list
    oos_equity:      list
    oos_metrics:     dict
    holdout_params:  dict
    holdout_metrics: dict
    holdout_trades:  list
    overfit_risk:    str     # low | medium | high | unknown
    initial_balance: float


def build_windows(
    start: int,
    end: int,
    n_folds: int,
    oos_ratio: float,
    holdout_ratio: float,
) -> tuple[list[Window], Window]:
    """
    Divide [start, end) in finestre IS scorrevoli con OOS contigue, più un holdout finale.
    L'holdout riceve anch'esso una finestra IS per la scelta dei parametri.
    """
    if n_folds <= 0:
        raise ValueError("n_folds deve essere maggiore di zero")
    if not 0 < oos_ratio < 1:
        raise ValueError("oos_ratio deve essere tra 0 e 1")
    if not 0 <= holdout_ratio < 1:
        raise ValueError("holdout_ratio deve essere tra 0 e 1")
    if end <= start:
        raise ValueError("Intervallo di date vuoto")

    holdout_start = end - int((end - start) * holdout_ratio)
    working = holdout_start - start

    # is_len + n_folds × oos_len = working, con oos / (is + oos) = oos_ratio
    is_over_oos = (1 - oos_ratio) / oos_ratio
    oos_len = int(working / (n_folds + is_over_oos))
    is_len  = working - n_folds * oos_len

    windows = [
        Window(
            fold=fold,
            is_start=start + fold * oos_len,
            is_end=start + fold * oos_len + is_len,
            oos_start=start + fold * oos_len + is_len,
            oos_end=start + (fold + 1) * oos_len + is_len,
        )
        for fold in range(n_folds)
    ]
    holdout = Window(
        fold=n_folds,
        is_start=holdout_start - is_len,
        is_end=holdout_start,
        oos_start=holdout_start,
        oos_end=end,
    )
    return windows, holdout


def expand_grid(grid: dict[str, list]) -> list[dict]:
    """Tutte le combinazioni della griglia. La prima usa i primi valori di ogni lista."""
    if not grid:
        return [{}]
    keys = list(grid)
    return [dict(zip(keys, values)) for values in product(*(grid[k] for k in keys))]


def apply_params(blocks: list[dict], params: dict) -> list[dict]:
    """Copie dei blocchi strategia con la variante applicata, entro i limiti di auto-tuning."""
    bounds = config.SELF_IMPROVE_BOUNDS
    result = copy.deepcopy(blocks)
    for block in result:
        if "min_confidence_offset" in params and "min_confidence" in block:
            lo, hi = bounds["min_confidence"]
            block["min_confidence"] = min(hi, max(lo, block["min_confidence"] + params["min_confidence_offset"]))
        if "tp_atr_scale" in params and "tp_atr_multiplier" in block:
            lo, hi = bounds["tp_atr_multiplier"]
            block["tp_atr_multiplier"] = min(hi, max(lo, block["tp_atr_multiplier"] * params["tp_atr_scale"]))
        if "sl_atr_scale" in params and "sl_atr_multiplier" in block:
            lo, hi = bounds["sl_atr_multiplier"]
            block["sl_atr_multiplier"] = min(hi, max(lo, block["sl_atr_multiplier"] * params["sl_atr_scale"]))
    return result


class WalkForward:

    def __init__(
        self,
        run_window: Callable[[int, int, dict, float], object],
        param_grid: Optional[dict[str, list]] = None,
        n_folds: Optional[int] = None,
        oos_ratio: Optional[float] = None,
        holdout_ratio: Optional[float] = None,
        min_is_trades: Optional[int] = None,
        progress: Optional[Callable[[str], None]] = None,
    ):
        """
        run_window: (inizio, fine, variante, balance iniziale) → SimResult
        """
        self._run      = run_window
        self._params   = expand_grid(config.BT_WF_PARAM_GRID if param_grid is None else param_grid)
        self._folds    = n_folds if n_folds is not None else config.BT_WALK_FORWARD_FOLDS
        self._oos      = oos_ratio if oos_ratio is not None else config.BT_OOS_RATIO
        self._holdout  = holdout_ratio if holdout_ratio is not None else config.BT_HOLDOUT_RATIO
        self._min_trades = min_is_trades if min_is_trades is not None else config.BT_WF_MIN_IS_TRADES
        self._progress = progress or (lambda message: None)

    def run(self, start: int, end: int, initial_balance: float) -> WalkForwardResult:
        windows, holdout_window = build_windows(start, end, self._folds, self._oos, self._holdout)

        folds: list[FoldResult] = []
        oos_trades: list = []
        oos_equity: list = []
        balance = initial_balance

        for window in windows:
            self._progress(f"Fold {window.fold + 1}/{len(windows)}: ottimizzazione IS")
            params, is_metrics = self._select(window, initial_balance)

            self._progress(f"Fold {window.fold + 1}/{len(windows)}: OOS con {params}")
            result = self._run(window.oos_start, window.oos_end, params, balance)
            oos_metrics = compute_metrics(result.trades, result.equity_curve, balance)
            oos_trades.extend(result.trades)
            oos_equity.extend(result.equity_curve)
            balance = result.final_balance

            folds.append(FoldResult(
                window=window,
                params=params,
                is_metrics=is_metrics,
                oos_metrics=oos_metrics,
                overfit_score=overfit_score(is_metrics, oos_metrics),
            ))

        self._progress("Holdout: scelta dei parametri")
        holdout_params, _ = self._select(holdout_window, initial_balance)
        self._progress(f"Holdout: esecuzione con {holdout_params}")
        holdout = self._run(holdout_window.oos_start, holdout_window.oos_end, holdout_params, balance)

        return WalkForwardResult(
            folds=folds,
            oos_trades=oos_trades,
            oos_equity=oos_equity,
            oos_metrics=compute_metrics(oos_trades, oos_equity, initial_balance),
            holdout_params=holdout_params,
            holdout_metrics=compute_metrics(holdout.trades, holdout.equity_curve, balance),
            holdout_trades=holdout.trades,
            overfit_risk=aggregate_overfit_risk(folds),
            initial_balance=initial_balance,
        )

    def _select(self, window: Window, initial_balance: float) -> tuple[dict, dict]:
        """Sceglie la variante col miglior SQN sulla sola finestra IS."""
        best_params: Optional[dict] = None
        best_metrics: Optional[dict] = None
        base_metrics: Optional[dict] = None

        for params in self._params:
            result  = self._run(window.is_start, window.is_end, params, initial_balance)
            metrics = compute_metrics(result.trades, result.equity_curve, initial_balance)
            if base_metrics is None:
                base_metrics = metrics
            if metrics["trades"] < self._min_trades:
                continue
            if best_metrics is None or metrics["sqn"] > best_metrics["sqn"]:
                best_params, best_metrics = params, metrics

        if best_params is None:
            # Nessuna variante ha trade a sufficienza: resta la configurazione attuale
            return self._params[0], base_metrics
        return best_params, best_metrics


def overfit_score(is_metrics: dict, oos_metrics: dict) -> float:
    """0 = OOS come IS, 1 = forte peggioramento. 0.5 se già IS non guadagna."""
    is_expectancy = is_metrics["expectancy_r"]
    if is_expectancy <= 0:
        return 0.5
    degradation = max(0.0, 1.0 - oos_metrics["expectancy_r"] / is_expectancy)
    win_rate_drop = max(0.0, is_metrics["win_rate"] - oos_metrics["win_rate"])
    return min(1.0, 0.6 * degradation + 0.8 * win_rate_drop)


def aggregate_overfit_risk(folds: list[FoldResult]) -> str:
    if not folds:
        return "unknown"
    average = sum(f.overfit_score for f in folds) / len(folds)
    if average < 0.25:
        return "low"
    if average < 0.50:
        return "medium"
    return "high"


# ─── Monte Carlo ──────────────────────────────────────────────────────────────

@dataclass
class MonteCarloStats:
    runs:                   int
    trades_per_run:         int
    median_return_pct:      float
    p5_return_pct:          float
    p95_return_pct:         float
    median_final_balance:   float
    prob_of_ruin:           float   # Balance sotto la soglia di rovina
    ruin_balance_pct:       float
    prob_drawdown_limit:    float   # Drawdown oltre il kill switch
    drawdown_limit_pct:     float
    median_max_drawdown_pct: float
    p95_max_drawdown_pct:   float
    sufficient_data:        bool = True


def monte_carlo(
    trades: list,
    starting_balance: float,
    runs: Optional[int] = None,
    ruin_balance_pct: Optional[float] = None,
    drawdown_limit_pct: Optional[float] = None,
    seed: Optional[int] = 42,
) -> MonteCarloStats:
    """Distribuzione dei risultati ricampionando i trade, con sizing sul balance corrente."""
    if starting_balance <= 0:
        raise ValueError("starting_balance deve essere maggiore di zero")

    runs = runs if runs is not None else config.BT_MONTE_CARLO_RUNS
    ruin_pct = ruin_balance_pct if ruin_balance_pct is not None else config.BT_MC_RUIN_BALANCE_PCT
    limit_pct = drawdown_limit_pct if drawdown_limit_pct is not None else config.RUIN_DRAWDOWN_KILL_PCT

    if len(trades) < 10:
        return MonteCarloStats(
            runs=0, trades_per_run=len(trades),
            median_return_pct=0.0, p5_return_pct=0.0, p95_return_pct=0.0,
            median_final_balance=starting_balance,
            prob_of_ruin=0.0, ruin_balance_pct=ruin_pct,
            prob_drawdown_limit=0.0, drawdown_limit_pct=limit_pct,
            median_max_drawdown_pct=0.0, p95_max_drawdown_pct=0.0,
            sufficient_data=False,
        )

    samples = [
        (t.r_multiple, t.risk_amount / t.balance_at_entry)
        for t in trades
        if t.balance_at_entry > 0
    ]
    ruin_level = starting_balance * ruin_pct / 100
    rng = random.Random(seed)

    finals: list[float] = []
    drawdowns: list[float] = []
    ruined = 0
    over_limit = 0

    for _ in range(runs):
        balance = peak = starting_balance
        worst = 0.0
        was_ruined = False
        for r_multiple, risk_fraction in rng.choices(samples, k=len(samples)):
            balance += balance * risk_fraction * r_multiple
            peak = max(peak, balance)
            worst = max(worst, (peak - balance) / peak)
            if balance <= ruin_level:
                was_ruined = True
                break
        finals.append(balance)
        drawdowns.append(worst)
        ruined += int(was_ruined)
        over_limit += int(worst * 100 >= limit_pct)

    finals.sort()
    drawdowns.sort()
    to_return = lambda value: (value / starting_balance - 1) * 100

    return MonteCarloStats(
        runs=runs,
        trades_per_run=len(samples),
        median_return_pct=to_return(_percentile(finals, 0.50)),
        p5_return_pct=to_return(_percentile(finals, 0.05)),
        p95_return_pct=to_return(_percentile(finals, 0.95)),
        median_final_balance=round(_percentile(finals, 0.50), 2),
        prob_of_ruin=ruined / runs,
        ruin_balance_pct=ruin_pct,
        prob_drawdown_limit=over_limit / runs,
        drawdown_limit_pct=limit_pct,
        median_max_drawdown_pct=_percentile(drawdowns, 0.50) * 100,
        p95_max_drawdown_pct=_percentile(drawdowns, 0.95) * 100,
    )


def _percentile(ordered: list[float], fraction: float) -> float:
    return ordered[min(len(ordered) - 1, int(len(ordered) * fraction))]
