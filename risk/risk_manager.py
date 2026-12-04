"""
risk/risk_manager.py
====================
Risk Manager Unificato — Versione Multi-Strategia

  - compute_trade_setup() accetta un parametro opzionale `strategy_cfg`
    che permette a ogni strategia di passare i propri parametri SL/TP/Kelly.
  - Il volume deriva dalla perdita monetaria prevista da MT5 (risk/sizing.py).
  - I limiti di perdita si misurano sull'equity e, una volta raggiunti,
    restano attivi anche se l'equity recupera:
        giornaliero  → fino al giorno UTC successivo
        settimanale  → fino alla settimana ISO (UTC) successiva
        drawdown     → fino al reset manuale (main.py --reset-risk-halt)
  - Con `state_path` lo stato sopravvive ai riavvii. Senza, resta in memoria:
    il backtest non deve mai leggere o scrivere lo stato del conto reale.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

import MetaTrader5 as mt5
import pandas as pd

import config
from utils.logger import get_logger
from risk.risk_engine import RiskEngine, AccountState, RiskParameters
from risk.sizing import monetary_risk, normalize_price, size_position
from signals.scoring import Direction

logger = get_logger(__name__)

_PEAK_SAVE_INTERVAL_SECONDS = 60


@dataclass
class TradeSetup:
    """Output finale pronto per broker_connector.open_trade()."""
    symbol:           str
    direction:        str     # "buy" | "sell"
    volume:           float   # Lotti MT5
    entry_price:      float
    stop_loss:        float
    take_profit:      float
    atr:              float
    risk_amount:      float   # Perdita prevista allo SL col volume reale
    r_r_ratio:        float
    approved:         bool
    rejection_reason: Optional[str] = None
    risk_budget:      float = 0.0   # Perdita massima autorizzata


@dataclass
class ExecutionCheck:
    """Esito del controllo finale sul prezzo eseguibile."""
    volume:           float = 0.0
    price:            float = 0.0
    risk_amount:      float = 0.0
    rejection_reason: Optional[str] = None

    @property
    def approved(self) -> bool:
        return self.rejection_reason is None


def _utc_now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _week_id(day: date) -> str:
    iso = day.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


class RiskManager:
    """
    Punto di accesso unico per tutto il risk management.
    Istanziato una volta in main.py e passato a StrategyManager
    che lo condivide tra tutte le strategie.
    """

    def __init__(
        self,
        state_path: Optional[str] = None,
        clock: Optional[Callable[[], datetime]] = None,
        profit_calc: Optional[Callable] = None,
    ):
        # clock: ora UTC corrente; il backtest passa il tempo simulato
        self._clock = clock
        # profit_calc: al posto di order_calc_profit; il backtest passa il cambio storico
        self._profit_calc = profit_calc
        # Default: usa STRAT_TREND come base per il RiskEngine
        # I parametri vengono sovrascritti a runtime da compute_trade_setup()
        # in base alla strategia che ha generato il segnale
        base_cfg          = config.build_strategy_config(config.STRAT_TREND)
        self._engine      = RiskEngine(base_cfg)
        self._base_cfg    = base_cfg
        self._state_path  = state_path
        self._last_peak_save = 0.0

        self.account = self._new_account()
        if state_path:
            self._load_state()

    @staticmethod
    def _new_account() -> AccountState:
        return AccountState(
            balance=0.0,
            peak_equity=0.0,
            daily_start_equity=0.0,
            daily_date=_utc_now().date(),
        )

    def _now(self) -> datetime:
        return self._clock() if self._clock else _utc_now()

    # ─── Aggiornamento stato account ──────────────────────────────

    def update_account(
        self,
        balance: float,
        equity: Optional[float] = None,
        login: Optional[int] = None,
    ) -> None:
        """Sincronizza balance ed equity e aggiorna i riferimenti di rischio."""
        a = self.account

        if login is not None and a.login != login:
            if a.login is not None:
                logger.warning(
                    "Conto cambiato (%s → %s): lo stato di rischio riparte da zero",
                    a.login, login,
                )
                self.account = a = self._new_account()
            a.login = login

        a.balance = balance
        a.equity  = balance if equity is None else equity
        current   = a.current_equity
        changed   = False

        today = self._now().date()
        if a.daily_start_equity <= 0 or a.daily_date != today:
            a.daily_start_equity = current
            a.daily_date         = today
            a.daily_limit_hit    = False
            changed = True
            logger.info("Riferimento giornaliero impostato: equity %.2f", current)

        week = _week_id(today)
        if a.weekly_start_equity <= 0 or a.week_id != week:
            a.weekly_start_equity = current
            a.week_id             = week
            a.weekly_limit_hit    = False
            changed = True
            logger.info("Riferimento settimanale impostato: equity %.2f (%s)", current, week)

        peak_moved = current > a.peak_equity
        if peak_moved:
            a.peak_equity = current

        now = time.time()
        if changed or (peak_moved and now - self._last_peak_save >= _PEAK_SAVE_INTERVAL_SECONDS):
            self._last_peak_save = now
            self._save_state()

    def update_after_trade(self, was_winner: bool) -> None:
        """Aggiorna contatori win/loss consecutivi."""
        if was_winner:
            self.account.consecutive_wins   += 1
            self.account.consecutive_losses  = 0
        else:
            self.account.consecutive_losses += 1
            self.account.consecutive_wins    = 0
        self.account.total_trades += 1
        self._save_state()

    # ─── Calcolo setup trade ──────────────────────────────────────

    def compute_trade_setup(
        self,
        symbol:         str,
        direction:      Direction,
        df_ltf:         pd.DataFrame,
        confidence:     float,
        atr_ratio:      float,
        open_positions: int = 0,
        strategy_cfg:   Optional[dict] = None,
        target_price:   Optional[float] = None,
    ) -> TradeSetup:
        """
        Calcola SL, TP e volume per il trade.

        Parameters
        ----------
        strategy_cfg : dict opzionale
            Se passato, sovrascrive i parametri SL/TP/Kelly/trailing del
            RiskEngine con quelli specifici della strategia corrente.
            Formato atteso: output di config.build_strategy_config(STRAT_*)
            Se None, usa i parametri di STRAT_TREND (default).
        target_price : float opzionale
            Take profit deciso dalla strategia al posto del multiplo di ATR.
        """
        side = "buy" if direction == Direction.LONG else "sell"

        def rejected(reason: Optional[str]) -> TradeSetup:
            return TradeSetup(
                symbol=symbol, direction=side,
                volume=0.0, entry_price=0.0, stop_loss=0.0, take_profit=0.0,
                atr=0.0, risk_amount=0.0, r_r_ratio=0.0,
                approved=False, rejection_reason=reason,
            )

        block_reason = self.entry_block_reason()
        if block_reason:
            return rejected(block_reason)

        # Costruisci la configurazione per questa specifica strategia
        effective_cfg = strategy_cfg if strategy_cfg is not None else self._base_cfg

        # Aggiorna il balance nel cfg effettivo
        effective_cfg["risk"]["account_balance"] = self.account.balance

        # Ricrea il RiskEngine con i parametri della strategia corrente
        # (operazione leggera — solo assegnazione di valori)
        engine = RiskEngine(effective_cfg)

        risk: RiskParameters = engine.compute(
            df=df_ltf,
            direction=direction,
            confidence=confidence,
            account=self.account,
            current_atr_ratio=atr_ratio,
            open_positions=open_positions,
            target_price=target_price,
        )

        if not risk.approved:
            return rejected(risk.rejection_reason)

        sym_info = mt5.symbol_info(symbol)
        if sym_info is None:
            return rejected("symbol_info_unavailable")

        tick_size = sym_info.trade_tick_size
        digits    = sym_info.digits
        entry = normalize_price(risk.entry_price, tick_size, digits)
        sl    = normalize_price(risk.stop_loss,   tick_size, digits)
        tp    = normalize_price(risk.take_profit, tick_size, digits)

        sizing = size_position(
            symbol, direction == Direction.LONG, entry, sl, risk.risk_budget, sym_info,
            self._profit_calc,
        )
        if not sizing.approved:
            return rejected(sizing.rejection_reason)

        strat_name = effective_cfg.get("strategy_name", "unknown")
        logger.info(
            "[%s] %s %s | entry=%.5f SL=%.5f TP=%.5f | vol=%.2f lotti | "
            "budget=%.2f rischio_effettivo=%.2f %s | R/R=%.2f | ATR=%.5f",
            strat_name, symbol, direction.value, entry, sl, tp, sizing.volume,
            risk.risk_budget, sizing.risk_amount, self._account_currency(),
            risk.r_r_ratio, risk.atr,
        )

        return TradeSetup(
            symbol=symbol,
            direction=side,
            volume=sizing.volume,
            entry_price=entry, stop_loss=sl, take_profit=tp,
            atr=risk.atr, risk_amount=sizing.risk_amount,
            r_r_ratio=risk.r_r_ratio, approved=True,
            risk_budget=risk.risk_budget,
        )

    def check_execution(
        self,
        symbol:     str,
        direction:  str,
        volume:     float,
        stop_loss:  float,
        budget:     float,
    ) -> ExecutionCheck:
        """
        Ricalcola il rischio sul prezzo eseguibile subito prima dell'invio.

        Il segnale nasce sul close della candela: se il prezzo si è allontanato
        dallo stop, il volume viene ridotto, mai aumentato. Il trade è rifiutato
        se il rischio non rientra nel budget anche al lotto minimo.
        """
        is_buy = direction.lower() == "buy"

        tick     = mt5.symbol_info_tick(symbol)
        sym_info = mt5.symbol_info(symbol)
        if tick is None or sym_info is None or tick.bid <= 0 or tick.ask <= 0:
            return ExecutionCheck(rejection_reason="market_data_unavailable")

        price = tick.ask if is_buy else tick.bid
        return self.check_execution_at_price(
            symbol, is_buy, price, volume, stop_loss, budget, sym_info
        )

    def check_execution_at_price(
        self,
        symbol:    str,
        is_buy:    bool,
        price:     float,
        volume:    float,
        stop_loss: float,
        budget:    float,
        sym_info,
    ) -> ExecutionCheck:
        """Controllo di check_execution su un prezzo dato: il backtest passa quello simulato."""
        sizing = size_position(symbol, is_buy, price, stop_loss, budget, sym_info, self._profit_calc)
        if not sizing.approved:
            return ExecutionCheck(price=price, rejection_reason=sizing.rejection_reason)

        if sizing.volume >= volume:
            risk = monetary_risk(symbol, is_buy, volume, price, stop_loss, self._profit_calc)
            if risk is None:
                return ExecutionCheck(
                    price=price, rejection_reason="order_calc_profit_unavailable"
                )
            return ExecutionCheck(volume=volume, price=price, risk_amount=risk)

        logger.warning(
            "%s: volume ridotto da %.2f a %.2f sul prezzo eseguibile %.5f",
            symbol, volume, sizing.volume, price,
        )
        return ExecutionCheck(
            volume=sizing.volume, price=price, risk_amount=sizing.risk_amount
        )

    @staticmethod
    def _account_currency() -> str:
        info = mt5.account_info()
        return info.currency if info else ""

    # ─── Trailing stop ────────────────────────────────────────────

    def get_updated_sl(
        self,
        direction:     str,
        entry_price:   float,
        current_price: float,
        current_sl:    float,
        atr:           float,
    ) -> float:
        dir_enum = Direction.LONG if direction == "buy" else Direction.SHORT
        return self._engine.update_trailing_stop(
            direction=dir_enum,
            entry_price=entry_price,
            current_price=current_price,
            current_sl=current_sl,
            atr=atr,
        )

    # ─── Limiti di perdita ────────────────────────────────────────

    def entry_block_reason(self) -> Optional[str]:
        """
        Motivo per cui le nuove entrate sono bloccate, o None.
        La gestione delle posizioni già aperte non dipende da questo controllo.
        """
        a = self.account

        if self._is_drawdown_kill_reached():
            return f"halt_{a.halt_reason}"
        if self.is_weekly_limit_reached():
            return "weekly_loss_limit"
        if self.is_daily_limit_reached():
            return "daily_loss_limit"

        now = self._now()
        if a.consecutive_losses >= config.RUIN_MAX_CONSEC_LOSSES:
            a.is_paused   = True
            a.pause_until = now + timedelta(hours=config.RUIN_PAUSE_HOURS)
            logger.warning(
                "%d perdite consecutive: nuove entrate in pausa fino a %s",
                a.consecutive_losses, a.pause_until.isoformat(),
            )
            a.consecutive_losses = 0
            self._save_state()

        if a.is_paused:
            if a.pause_until is not None and now < a.pause_until:
                return "consecutive_losses_pause"
            a.is_paused   = False
            a.pause_until = None
            self._save_state()
            logger.info("Pausa terminata")

        return None

    def is_daily_limit_reached(self) -> bool:
        a = self.account
        if a.daily_limit_hit:
            return True
        if a.daily_start_equity <= 0:
            return False
        loss_pct = (a.daily_start_equity - a.current_equity) / a.daily_start_equity * 100
        if loss_pct >= config.RUIN_MAX_DAILY_LOSS_PCT:
            a.daily_limit_hit = True
            self._save_state()
            logger.warning(
                "Limite perdita giornaliera: %.2f%% (limite: %.2f%%) — blocco fino al prossimo giorno UTC",
                loss_pct, config.RUIN_MAX_DAILY_LOSS_PCT,
            )
            return True
        return False

    def is_weekly_limit_reached(self) -> bool:
        a = self.account
        if a.weekly_limit_hit:
            return True
        if a.weekly_start_equity <= 0:
            return False
        loss_pct = (a.weekly_start_equity - a.current_equity) / a.weekly_start_equity * 100
        if loss_pct >= config.WEEKLY_LOSS_LIMIT_PCT:
            a.weekly_limit_hit = True
            self._save_state()
            logger.warning(
                "Limite perdita settimanale: %.2f%% (limite: %.2f%%) — blocco fino a lunedì 00:00 UTC",
                loss_pct, config.WEEKLY_LOSS_LIMIT_PCT,
            )
            return True
        return False

    def _is_drawdown_kill_reached(self) -> bool:
        a = self.account
        if a.halt_reason:
            return True
        if a.peak_equity <= 0:
            return False
        drawdown = (a.peak_equity - a.current_equity) / a.peak_equity * 100
        if drawdown >= config.RUIN_DRAWDOWN_KILL_PCT:
            a.halt_reason = f"drawdown_{drawdown:.2f}pct"
            self._save_state()
            logger.critical(
                "DRAWDOWN KILL SWITCH: %.2f%% dal picco %.2f. Nuove entrate bloccate "
                "fino al reset manuale (main.py --reset-risk-halt).",
                drawdown, a.peak_equity,
            )
            return True
        return False

    def reset_halt(self) -> None:
        """Reset manuale: il picco riparte dall'equity alla prossima sincronizzazione."""
        self.account.halt_reason = None
        self.account.peak_equity = 0.0
        self._save_state()
        logger.warning("Blocco drawdown azzerato manualmente")

    # ─── Persistenza ──────────────────────────────────────────────

    def _save_state(self) -> None:
        if not self._state_path:
            return
        a = self.account
        state = {
            "login":               a.login,
            "peak_equity":         a.peak_equity,
            "daily_date":          a.daily_date.isoformat(),
            "daily_start_equity":  a.daily_start_equity,
            "daily_limit_hit":     a.daily_limit_hit,
            "week_id":             a.week_id,
            "weekly_start_equity": a.weekly_start_equity,
            "weekly_limit_hit":    a.weekly_limit_hit,
            "halt_reason":         a.halt_reason,
            "consecutive_losses":  a.consecutive_losses,
            "consecutive_wins":    a.consecutive_wins,
            "total_trades":        a.total_trades,
            "is_paused":           a.is_paused,
            "pause_until":         a.pause_until.isoformat() if a.pause_until else None,
        }
        tmp_path = f"{self._state_path}.tmp"
        try:
            directory = os.path.dirname(self._state_path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(state, fh, indent=2)
            os.replace(tmp_path, self._state_path)
        except OSError as exc:
            logger.error("Impossibile salvare lo stato di rischio: %s", exc)

    def _load_state(self) -> None:
        if not os.path.exists(self._state_path):
            return
        a = self.account
        try:
            with open(self._state_path, encoding="utf-8") as fh:
                state = json.load(fh)
            pause_until = state["pause_until"]
            a.login               = state["login"]
            a.peak_equity         = float(state["peak_equity"])
            a.daily_date          = date.fromisoformat(state["daily_date"])
            a.daily_start_equity  = float(state["daily_start_equity"])
            a.daily_limit_hit     = bool(state["daily_limit_hit"])
            a.week_id             = state["week_id"]
            a.weekly_start_equity = float(state["weekly_start_equity"])
            a.weekly_limit_hit    = bool(state["weekly_limit_hit"])
            a.halt_reason         = state["halt_reason"]
            a.consecutive_losses  = int(state["consecutive_losses"])
            a.consecutive_wins    = int(state["consecutive_wins"])
            a.total_trades        = int(state["total_trades"])
            a.is_paused           = bool(state["is_paused"])
            a.pause_until         = datetime.fromisoformat(pause_until) if pause_until else None
            logger.info("Stato di rischio ripristinato da %s", self._state_path)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # Limiti sconosciuti: meglio non operare che ripartire da zero in silenzio.
            backup = f"{self._state_path}.corrupt"
            try:
                shutil.copyfile(self._state_path, backup)
            except OSError:
                backup = "(copia non riuscita)"
            self.account = self._new_account()
            self.account.halt_reason = "state_file_corrupt"
            logger.critical(
                "Stato di rischio illeggibile (%s). Copia: %s. Nuove entrate bloccate "
                "fino al reset manuale (main.py --reset-risk-halt).",
                exc, backup,
            )
