"""
backtest/historical_runner.py
=============================
Backtest storico da riga di comando: scarica i dati da MT5, esegue il simulatore
di portafoglio (backtest/portfolio.py) e salva i risultati.

Uso:
  python -m backtest.historical_runner --years 3
  python -m backtest.historical_runner --years 3 --walk-forward --monte-carlo
  python -m backtest.historical_runner --years 3 --symbols EURUSD XAUUSD --balance 5000

Cosa scrive:
  backtest/results/<data_ora>/   summary.json, trades.csv, equity.csv
  logs/backtest.log              log separato da quello del bot
  ai/trades.db                   solo con --save-db, con source = 'backtest'

Non scrive i file state/performance_*.json e state/risk_state.json. Dal terminale MT5 legge
soltanto: può girare mentre il bot è attivo, ma non invia ordini e non fa login.
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import os
import sys
import time
from typing import Optional
import uuid

import numpy as np
import pandas as pd

import config

logger = logging.getLogger(__name__)

# Riscaldamento prima della prima barra negoziabile: 250 H4 sono circa 42 giorni di mercato
_WARMUP_DAYS = 75
_HOUR_SECONDS = 3600
_LAST_MINUTE_OF_HOUR = 3599
_MAX_FORMULA_ERROR = 0.02  # Tolleranza: il cambio dell'ultima barra non è quello di questo istante

# Spread tipici in % del prezzo, solo per simboli senza alcuno spread nello storico
DEFAULT_SPREAD_PCT: dict[str, float] = {
    "EURUSD": 0.003,
    "GBPUSD": 0.004,
    "XAUUSD": 0.025,
    "XUSTEC": 0.020,
    "XUS500": 0.015,
    "XUS30":  0.015,
}


def _separate_bot_log() -> None:
    """Va eseguita prima di importare i moduli del bot: i logger leggono config all'import."""
    config.LOG_FILE  = config.BT_LOG_FILE
    config.LOG_LEVEL = "ERROR"


def _utc_from_seconds(seconds: int) -> datetime:
    """Tempo MT5 → datetime aware: copy_rates_range lo confronta col tempo delle barre."""
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


def fetch_m1(symbol: str, hour_start: int) -> Optional[np.ndarray]:
    """
    Candele M1 dell'ora che inizia a hour_start.
    Un datetime senza fuso verrebbe spostato dall'ora locale del PC, quindi serve l'UTC.
    """
    import MetaTrader5 as mt5

    rates = mt5.copy_rates_range(
        symbol,
        mt5.TIMEFRAME_M1,
        _utc_from_seconds(hour_start),
        _utc_from_seconds(hour_start + _LAST_MINUTE_OF_HOUR),
    )
    if rates is None or len(rates) == 0:
        return None
    return rates[(rates["time"] >= hour_start) & (rates["time"] < hour_start + _HOUR_SECONDS)]


class HistoricalRunner:

    def __init__(
        self,
        years: int = 3,
        symbols: Optional[list[str]] = None,
        initial_balance: Optional[float] = None,
        slippage_spread_mult: Optional[float] = None,
        verbose: bool = True,
        start_from: Optional[datetime] = None,
        active_periods: Optional[list] = None,
    ) -> None:
        """
        start_from     : prima barra simulata (UTC); lo storico precedente serve solo da riscaldamento
        active_periods : periodi UTC in cui il bot era acceso, al posto dell'orario di config
        """
        if years <= 0:
            raise ValueError("years deve essere maggiore di zero")
        if initial_balance is not None and initial_balance <= 0:
            raise ValueError("initial_balance deve essere maggiore di zero")

        self.years    = years
        self._symbols = symbols or config.SYMBOLS
        self._balance = initial_balance
        self._slip    = slippage_spread_mult
        self.verbose  = verbose
        self._start_from = start_from
        self._periods    = active_periods

    # ── Punto di ingresso pubblico ─────────────────────────────────────────────

    def run(
        self,
        walk_forward: bool = False,
        run_monte_carlo: bool = False,
        save_db: bool = False,
        exclude_holdout: bool = False,
    ) -> dict:
        """
        exclude_holdout: si ferma prima dell'ultima parte dei dati, così le correzioni
        alle strategie non vengono tarate sul periodo che dovrà giudicarle.
        """
        import MetaTrader5 as mt5

        if self._start_from is not None and (walk_forward or exclude_holdout or save_db):
            raise RuntimeError("Con una data di inizio il backtest è un replay: niente walk-forward, holdout o DB")

        _separate_bot_log()

        from backtest.engine import WalkForward, apply_params, compute_metrics, monte_carlo
        from backtest.portfolio import PortfolioSimulator, utc_to_server

        if not mt5.initialize():
            raise RuntimeError(f"Impossibile collegarsi a MT5: {mt5.last_error()}")

        started = time.time()
        try:
            self._check_server_clock()
            account = mt5.account_info()
            if account is None:
                raise RuntimeError(f"Conto MT5 non disponibile: {mt5.last_error()}")
            balance = self._balance if self._balance is not None else account.balance

            data, start, end = self._load_data()
            if not data:
                raise RuntimeError("Nessun simbolo con dati sufficienti")
            if exclude_holdout:
                end -= int((end - start) * config.BT_HOLDOUT_RATIO)
            if self._start_from is not None:
                start = max(start, utc_to_server(self._start_from))
                if start >= end:
                    raise RuntimeError("La data di inizio è oltre i dati disponibili")

            fx = self._load_fx(data, account.currency)
            self._check_profit_formula(data, fx)

            def simulator(params: dict, initial: float) -> PortfolioSimulator:
                return PortfolioSimulator(
                    data,
                    initial_balance=initial,
                    strategy_blocks=apply_params(config.get_all_strategies(), params),
                    m1_fetcher=fetch_m1,
                    slippage_spread_mult=self._slip,
                    fx=fx,
                    active_periods=self._periods,
                )

            self._say(f"Simulazione di portafoglio: {list(data)}, capitale {balance:.2f} {account.currency}")
            result = simulator({}, balance).run(start, end)
            self.last_result = result
            metrics = compute_metrics(result.trades, result.equity_curve, balance)

            summary = {
                "run_id":        str(uuid.uuid4()),
                "created_at":    datetime.now(tz=timezone.utc).isoformat(timespec="seconds"),
                "symbols":       list(data),
                "period":        [_utc_from_seconds(start).isoformat(), _utc_from_seconds(end).isoformat()],
                "currency":      account.currency,
                "fx_conversion": "historical",
                "operating_hours": config.BT_OPERATING_HOURS if self._periods is None else None,
                "active_periods": [
                    [s.isoformat(), e.isoformat()] for s, e in self._periods
                ] if self._periods is not None else None,
                "spread_add_points": {
                    symbol: config.BT_SPREAD_ADD_POINTS.get(symbol, 0) for symbol in data
                },
                "metrics":       metrics,
                "by_strategy":   self._grouped(result.trades, "strategy_name", balance),
                "by_symbol":     self._grouped(result.trades, "symbol", balance),
                "by_regime":     self._grouped(result.trades, "regime", balance),
                "by_strategy_symbol": self._grouped(result.trades, ("strategy_name", "symbol"), balance),
                "by_strategy_regime": self._grouped(result.trades, ("strategy_name", "regime"), balance),
                "exit_reasons":  self._count(t.exit_reason for t in result.trades),
                "rejections":    dict(result.rejections.most_common()),
                "blocked_hours": dict(result.blocked_hours.most_common()),
                "halted_at":     result.halted_at.isoformat() if result.halted_at else None,
                "halt_reason":   result.halt_reason,
                "m1_resolved":   result.m1_resolved,
                "m1_missing":    result.m1_missing,
            }

            trades_for_mc = result.trades
            if walk_forward:
                wf = WalkForward(
                    lambda s, e, params, initial: simulator(params, initial).run(s, e),
                    progress=self._say,
                ).run(start, end, balance)
                summary["walk_forward"] = self._walk_forward_summary(wf)
                trades_for_mc = wf.oos_trades
                summary["monte_carlo_source"] = "walk_forward_oos"
            elif run_monte_carlo:
                summary["monte_carlo_source"] = "full_run"

            if run_monte_carlo:
                summary["monte_carlo"] = asdict(monte_carlo(trades_for_mc, balance))

            summary["elapsed_seconds"] = round(time.time() - started, 1)
            summary["results_dir"] = self._save(summary, result)

            if save_db:
                self._save_to_db(summary["run_id"], result.trades)
                if walk_forward:
                    self._save_to_db(summary["run_id"], wf.oos_trades, dataset="out_of_sample")

            self._print_summary(summary)
            return summary
        finally:
            mt5.shutdown()

    # ── Dati ──────────────────────────────────────────────────────────────────

    def _load_data(self) -> tuple[dict, int, int]:
        import MetaTrader5 as mt5
        from backtest.portfolio import SymbolData

        now   = datetime.now(tz=timezone.utc) + timedelta(days=1)
        first = now - timedelta(days=int(self.years * 365.25))
        load_from = first - timedelta(days=_WARMUP_DAYS)

        data: dict = {}
        last_bar = 0
        for symbol in self._symbols:
            sym_info = mt5.symbol_info(symbol)
            if sym_info is None or not mt5.symbol_select(symbol, True):
                logger.error("%s: simbolo non disponibile", symbol)
                self._say(f"{symbol}: simbolo non disponibile, escluso")
                continue

            ltf = self._rates(symbol, mt5.TIMEFRAME_H1, load_from, now)
            htf = self._rates(symbol, mt5.TIMEFRAME_H4, load_from, now)
            if ltf is None or htf is None or len(ltf) < 300 or len(htf) < 250:
                self._say(f"{symbol}: storico insufficiente, escluso")
                continue

            coverage = (ltf["time"].iloc[-1] - ltf["time"].iloc[0]) / 86400 / 365.25
            self._say(f"{symbol}: {len(ltf)} barre H1 ({coverage:.1f} anni), {len(htf)} barre H4")

            data[symbol] = SymbolData(
                symbol, ltf, htf, sym_info,
                fallback_spread_pct=DEFAULT_SPREAD_PCT.get(symbol, 0.02),
            )
            last_bar = max(last_bar, int(ltf["time"].iloc[-1]))

        return data, int(first.timestamp()), last_bar + 1

    def _load_fx(self, data: dict, account_currency: str):
        """Cambi H1 per ogni valuta di profitto, anche se la coppia non è tra quelle simulate."""
        import MetaTrader5 as mt5
        from backtest.fx import HistoricalFx

        first_bar = min(int(item.times[0]) for item in data.values())
        start = _utc_from_seconds(first_bar)
        end   = datetime.now(tz=timezone.utc) + timedelta(days=1)

        rates: dict = {}
        for currency in {item.sym_info.currency_profit for item in data.values()} - {account_currency}:
            direct, inverse = account_currency + currency, currency + account_currency
            pair = next(
                (name for name in (direct, inverse)
                 if mt5.symbol_info(name) is not None and mt5.symbol_select(name, True)),
                None,
            )
            frame = self._rates(pair, mt5.TIMEFRAME_H1, start, end) if pair else None
            if frame is None:
                raise RuntimeError(f"Nessuno storico per convertire {currency} in {account_currency}")
            values = frame["open"].to_numpy(dtype=float)
            rates[currency] = (
                frame["time"].to_numpy(dtype=np.int64),
                values if pair == direct else 1.0 / values,
            )
            self._say(f"Cambio storico {currency}: {pair}, {len(frame)} barre H1")
        return HistoricalFx(account_currency, rates)

    @staticmethod
    def _check_profit_formula(data: dict, fx) -> None:
        """La formula deve dare lo stesso importo del broker, altrimenti tutti i risultati sono sbagliati."""
        import MetaTrader5 as mt5

        for symbol, item in data.items():
            info = item.sym_info
            price = float(item.close[-1])
            target = price + 1000 * info.trade_tick_size
            broker = mt5.order_calc_profit(mt5.ORDER_TYPE_BUY, symbol, 1.0, price, target)
            if broker is None:
                raise RuntimeError(f"{symbol}: order_calc_profit non disponibile: {mt5.last_error()}")
            ours = fx.profit(info, mt5.ORDER_TYPE_BUY, 1.0, price, target, int(item.times[-1]))
            if abs(ours - broker) > abs(broker) * _MAX_FORMULA_ERROR:
                raise RuntimeError(
                    f"{symbol}: il calcolo del profitto dà {ours:.2f}, il broker {broker:.2f}"
                )

    @staticmethod
    def _rates(symbol: str, timeframe: int, start: datetime, end: datetime) -> Optional[pd.DataFrame]:
        """Barre chiuse, H4 native del broker comprese: l'ultima è ancora in formazione."""
        import MetaTrader5 as mt5

        rates = mt5.copy_rates_range(symbol, timeframe, start, end)
        if rates is None or len(rates) < 2:
            return None
        df = pd.DataFrame(rates).rename(columns={"tick_volume": "volume"})
        return df.sort_values("time").iloc[:-1].reset_index(drop=True)

    def _check_server_clock(self) -> None:
        """La simulazione assume UTC+2 / UTC+3 con l'ora legale USA: si verifica sul tick attuale."""
        from backtest.portfolio import server_to_utc
        from execution.broker_connector import estimate_server_offset

        observed = estimate_server_offset()
        if observed is None:
            self._say("Scarto del server non verificabile a mercato chiuso: uso la regola UTC+2/+3")
            return
        probe = int(datetime.now(tz=timezone.utc).timestamp()) + observed
        expected = probe - int(server_to_utc(probe).timestamp())
        if expected != observed:
            raise RuntimeError(
                f"Ora del server UTC{observed / 3600:+.1f}, la simulazione assume "
                f"UTC{expected / 3600:+.1f}: sessioni e limiti giornalieri sarebbero sfasati"
            )

    # ── Report ────────────────────────────────────────────────────────────────

    @staticmethod
    def _count(values) -> dict:
        counts: dict = {}
        for value in values:
            counts[value] = counts.get(value, 0) + 1
        return counts

    @staticmethod
    def _grouped(trades: list, attributes, balance: float) -> dict:
        """attributes: un campo del trade, o una tupla di campi per incrociarli."""
        fields = (attributes,) if isinstance(attributes, str) else attributes
        groups: dict[str, list] = {}
        for trade in trades:
            key = " | ".join(str(getattr(trade, field)) for field in fields)
            groups.setdefault(key, []).append(trade)

        report = {}
        for name, items in sorted(groups.items()):
            wins  = sum(t.pnl for t in items if t.pnl > 0)
            losses = abs(sum(t.pnl for t in items if t.pnl < 0))
            report[name] = {
                "trades":        len(items),
                "win_rate":      sum(1 for t in items if t.pnl > 0) / len(items),
                "net_pnl":       round(sum(t.pnl for t in items), 2),
                "expectancy_r":  sum(t.r_multiple for t in items) / len(items),
                "profit_factor": wins / losses if losses > 0 else (math.inf if wins > 0 else 0.0),
                "spread_cost":   round(sum(t.spread_cost for t in items), 2),
                "slippage_cost": round(sum(t.slippage_cost for t in items), 2),
                "swap":          round(sum(t.swap for t in items), 2),
                "commission":    round(sum(t.commission for t in items), 2),
                # Prezzi di esecuzione già al netto di spread e slippage: qui si rimettono
                "r_before_costs": sum(
                    (t.gross_pnl + t.spread_cost + t.slippage_cost) / t.risk_amount for t in items
                ) / len(items),
            }
        return report

    @staticmethod
    def _walk_forward_summary(wf) -> dict:
        def day(seconds: int) -> str:
            return _utc_from_seconds(seconds).date().isoformat()

        return {
            "folds": [
                {
                    "fold":      f.window.fold + 1,
                    "in_sample": [day(f.window.is_start), day(f.window.is_end)],
                    "out_of_sample": [day(f.window.oos_start), day(f.window.oos_end)],
                    "params":    f.params,
                    "is":        f.is_metrics,
                    "oos":       f.oos_metrics,
                    "overfit_score": round(f.overfit_score, 3),
                }
                for f in wf.folds
            ],
            "oos":            wf.oos_metrics,
            "holdout_params": wf.holdout_params,
            "holdout":        wf.holdout_metrics,
            "overfit_risk":   wf.overfit_risk,
        }

    def _save(self, summary: dict, result) -> str:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        directory = os.path.join(config.BT_RESULTS_DIR, stamp)
        os.makedirs(directory, exist_ok=True)

        with open(os.path.join(directory, "summary.json"), "w", encoding="utf-8") as fh:
            json.dump(_json_safe(summary), fh, indent=2, ensure_ascii=False)

        with open(os.path.join(directory, "trades.csv"), "w", newline="", encoding="utf-8") as fh:
            if result.trades:
                rows = [asdict(trade) for trade in result.trades]
                writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)

        with open(os.path.join(directory, "equity.csv"), "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["time", "balance", "equity", "equity_low"])
            for point in result.equity_curve:
                writer.writerow([point.time.isoformat(), point.balance, point.equity, point.equity_low])

        return directory

    @staticmethod
    def _trade_to_db_row(trade) -> dict:
        result = "WIN" if trade.pnl > 0 else "LOSS" if trade.pnl < 0 else "BREAKEVEN"
        return {
            "trade_id": str(uuid.uuid4()),
            "symbol": trade.symbol,
            "strategy": trade.strategy_name,
            "direction": trade.direction,
            "regime": trade.regime,
            "entry_price": trade.entry_price,
            "exit_price": trade.exit_price,
            "stop_loss": trade.stop_loss,
            "take_profit": trade.take_profit,
            "volume": trade.volume,
            "result": result,
            "pnl": trade.pnl,
            "r_multiple": trade.r_multiple,
            "was_winner": trade.was_winner,
            "exit_reason": trade.exit_reason,
            "open_time": trade.entry_time.isoformat(),
            "close_time": trade.exit_time.isoformat(),
            "confidence": trade.confidence,
            "trade_quality": trade.trade_quality,
            "risk_score": trade.risk_score,
            "trend_score": trade.trend_score,
            "momentum_score": trade.momentum_score,
            "volume_score": trade.volume_score,
            "structure_score": trade.structure_score,
            "volatility_score": trade.volatility_score,
        }

    def _save_to_db(self, run_id: str, trades: list, dataset: str = "backtest") -> None:
        from ai.learning_module import LearningModule

        rows = [self._trade_to_db_row(trade) for trade in trades]
        inserted = LearningModule(dataset).record_backtest_trades(run_id, rows, dataset)
        self._say(f"DB: inseriti {inserted}/{len(rows)} trade con dataset='{dataset}', run {run_id}")

    def _say(self, message: str) -> None:
        if self.verbose:
            print(message, flush=True)

    def _print_summary(self, summary: dict) -> None:
        m = summary["metrics"]
        currency = summary["currency"]
        print("\n" + "=" * 68)
        print("RIEPILOGO BACKTEST DI PORTAFOGLIO")
        print("=" * 68)
        print(f"  Periodo: {summary['period'][0][:10]} → {summary['period'][1][:10]}")
        print(_metrics_line(m, currency))
        print(
            f"  Costi: spread {m['spread_cost']:.2f} | slippage {m['slippage_cost']:.2f} | "
            f"swap {m['swap']:.2f} | commissioni {m['commission']:.2f}"
        )

        for title, group in (
            ("strategia", summary["by_strategy"]),
            ("simbolo", summary["by_symbol"]),
            ("regime", summary["by_regime"]),
            ("strategia e simbolo", summary["by_strategy_symbol"]),
            ("strategia e regime", summary["by_strategy_regime"]),
        ):
            print(f"\n  Per {title}:")
            for name, g in group.items():
                print(
                    f"    {name:<34} {g['trades']:4d} trade | WR {g['win_rate'] * 100:3.0f}% | "
                    f"E {g['expectancy_r']:+.3f}R | PF {g['profit_factor']:.2f} | "
                    f"netto {g['net_pnl']:+.2f}"
                )

        print("\n  Costi per strategia (R senza costi → netti):")
        for name, g in summary["by_strategy"].items():
            print(
                f"    {name:<34} {g['r_before_costs']:+.3f}R → {g['expectancy_r']:+.3f}R | "
                f"spread {g['spread_cost']:.2f} | slippage {g['slippage_cost']:.2f} | "
                f"swap {g['swap']:.2f} | commissioni {g['commission']:.2f}"
            )

        if summary["rejections"]:
            print("\n  Segnali scartati:")
            for reason, count in summary["rejections"].items():
                print(f"    {reason:<40} {count}")
        if summary["blocked_hours"]:
            print("\n  Ore con nuove entrate bloccate:")
            for reason, count in summary["blocked_hours"].items():
                print(f"    {reason:<40} {count}")
        if summary["halted_at"]:
            print(
                f"\n  ATTENZIONE: kill switch del drawdown scattato il {summary['halted_at'][:10]}. "
                "Come nel live, da lì non si apre più nulla."
            )
        print(
            f"\n  Candele H1 decisive: {summary['m1_resolved']} risolte con M1, "
            f"{summary['m1_missing']} senza M1 (caso peggiore)"
        )

        wf = summary.get("walk_forward")
        if wf:
            print("\n  Walk-forward (ogni OOS usa parametri scelti solo sul suo IS):")
            for fold in wf["folds"]:
                print(
                    f"    {fold['fold']} OOS {fold['out_of_sample'][0]} → {fold['out_of_sample'][1]} | "
                    f"IS E {fold['is']['expectancy_r']:+.3f}R | OOS E {fold['oos']['expectancy_r']:+.3f}R, "
                    f"{fold['oos']['trades']} trade, {fold['oos']['net_pnl']:+.2f} | {fold['params']}"
                )
            print("  OOS complessivo:\n" + _metrics_line(wf["oos"], currency))
            print(f"  Holdout, usato una sola volta, {wf['holdout_params']}:\n" + _metrics_line(wf["holdout"], currency))
            print(f"  Rischio di overfitting: {wf['overfit_risk']}")

        mc = summary.get("monte_carlo")
        if mc:
            print(f"\n  Monte Carlo, trade da {summary['monte_carlo_source']}:")
            if not mc["sufficient_data"]:
                print("    Meno di 10 trade: non eseguito")
            else:
                print(
                    f"    {mc['runs']} simulazioni di {mc['trades_per_run']} trade | rendimento mediano "
                    f"{mc['median_return_pct']:+.1f}% (5°: {mc['p5_return_pct']:+.1f}%, "
                    f"95°: {mc['p95_return_pct']:+.1f}%)"
                )
                print(
                    f"    Max drawdown mediano {mc['median_max_drawdown_pct']:.1f}%, "
                    f"95° {mc['p95_max_drawdown_pct']:.1f}% | "
                    f"P(drawdown ≥ {mc['drawdown_limit_pct']:.0f}%) {mc['prob_drawdown_limit'] * 100:.1f}% | "
                    f"P(balance ≤ {mc['ruin_balance_pct']:.0f}% del capitale) {mc['prob_of_ruin'] * 100:.1f}%"
                )

        print(f"\n  Risultati: {summary['results_dir']} | tempo {summary['elapsed_seconds']:.0f}s")
        print("=" * 68 + "\n")


def _metrics_line(m: dict, currency: str) -> str:
    return (
        f"  {m['trades']} trade | WR {m['win_rate'] * 100:.1f}% | PF {m['profit_factor']:.2f} | "
        f"E {m['expectancy_r']:+.3f}R | netto {m['net_pnl']:+.2f} {currency} "
        f"({m['return_pct']:+.1f}%) | max DD {m['max_drawdown_pct']:.1f}% | Sharpe {m['sharpe']:.2f}"
    )


def _json_safe(value):
    """JSON non ammette infinito: un profit factor senza perdite diventa null."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _parse_start(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


# ─── Entry point da riga di comando ───────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Backtest storico di portafoglio di AdaptiveBot")
    parser.add_argument("--years", type=int, default=3, help="Anni di storia (default: 3)")
    parser.add_argument("--symbols", nargs="+", default=None, help="Simboli (default: tutti)")
    parser.add_argument("--balance", type=float, default=None, help="Capitale iniziale (default: balance del conto)")
    parser.add_argument("--slippage-mult", type=float, default=None, help="Slippage in frazioni dello spread")
    parser.add_argument("--walk-forward", action="store_true", help="Esegue anche il walk-forward")
    parser.add_argument("--monte-carlo", action="store_true", help="Esegue anche il Monte Carlo")
    parser.add_argument("--save-db", action="store_true", help="Salva i trade in ai/trades.db con source='backtest'")
    parser.add_argument("--exclude-holdout", action="store_true", help="Non usa l'ultima parte dei dati")
    parser.add_argument("--start", type=_parse_start, default=None,
                        help="Prima data simulata, AAAA-MM-GG in UTC (lo storico prima serve da riscaldamento)")
    parser.add_argument("--quiet", action="store_true", help="Meno output")
    args = parser.parse_args()

    # La console di Windows usa cp1252, che non ha tutti i simboli del riepilogo
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    runner = HistoricalRunner(
        years=args.years,
        symbols=args.symbols,
        initial_balance=args.balance,
        slippage_spread_mult=args.slippage_mult,
        verbose=not args.quiet,
        start_from=args.start,
    )
    try:
        runner.run(
            walk_forward=args.walk_forward,
            run_monte_carlo=args.monte_carlo,
            save_db=args.save_db,
            exclude_holdout=args.exclude_holdout,
        )
    except RuntimeError as exc:
        print(f"Backtest annullato: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
