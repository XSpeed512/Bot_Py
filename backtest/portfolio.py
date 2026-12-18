"""
backtest/portfolio.py
=====================
Simulatore di portafoglio: un solo conto e una sola linea temporale per tutti
i simboli, con lo stesso flusso del loop live.

Codice in comune col live:
  StrategyManager e strategie    segnali, regime, conflitti di direzione
  RiskManager                    budget, volume, limiti di perdita, pause
  risk.sizing                    perdita monetaria allo stop (order_calc_profit)
  compute_sl_move                break-even e trailing

Ciclo per ogni istante t in cui appare una nuova barra H1:
  1. swap delle notti passate;
  2. conto e limiti di perdita, valutati sul prezzo di apertura;
  3. segnali sulle sole barre già chiuse, come fa il live quando vede la barra
     nuova, ed esecuzione al prezzo di apertura di t con spread e slippage;
  4. gestione delle posizioni su t (uscite, poi break-even e trailing);
  5. balance ed equity di fine barra.

Regole sul prezzo. Le barre MT5 sono bid: un BUY esce al bid, un SELL esce al
bid più lo spread.
  - Stop: eseguito al livello, o all'apertura se il prezzo ci è già oltre (gap),
    con slippage sfavorevole.
  - Take profit: eseguito al livello, anche con un gap favorevole.
  - SL e TP nella stessa barra: decidono le candele M1 di quell'ora. Se anche una
    M1 li tocca entrambi, o le M1 mancano, vince lo SL: senza tick l'ordine non è
    conoscibile e si sceglie il caso peggiore.
  - Break-even e trailing si aggiornano sulla chiusura di ogni candela M1, oppure
    H1 se le M1 mancano: un massimo intrabar non sposta lo stop.

Limiti noti:
  - senza HistoricalFx gli importi usano il cambio di oggi (order_calc_profit);
  - il margine usa comunque il cambio di oggi (order_calc_margin);
  - lo spread corretto viene da una misura recente, applicata a tutto lo storico;
  - lo swap usa i valori attuali del simbolo;
  - il filtro news non è simulato (nel live è disabilitato).

Orario del bot (config.BT_OPERATING_HOURS). Fuori orario le barre continuano a
far scattare SL e TP, che stanno sul broker, ma non ci sono nuove entrate, stop
spostati e controlli di rischio. La prima entrata possibile è un'ora dopo
l'accensione: all'avvio il bot aspetta la prossima candela chiusa.
Con active_periods l'orario viene sostituito dai periodi in cui il bot è stato
davvero acceso: serve a rigiocare la demo.

Lo stato del conto reale non viene né letto né scritto.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import re
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import MetaTrader5 as mt5
import numpy as np
import pandas as pd

import config
from backtest.fx import HistoricalFx
from risk.position_manager import compute_sl_move
from risk.risk_manager import RiskManager
from risk.sizing import monetary_risk
from self_improve.tracker import PerformanceTracker, TradeRecord
from strategy.strategy_manager import StrategyManager
from utils.logger import get_logger
from utils.server_time import server_to_utc, utc_to_server  # noqa: F401  (usate anche da altri moduli)

logger = get_logger(__name__)

_HOUR = 3600
_H4_SECONDS = 4 * _HOUR

# Barre chiuse passate alle strategie: il live ne scarica una in più, quella aperta
LTF_WINDOW = config.CANDLES_LOOKBACK - 1
HTF_WINDOW = config.CANDLES_LOOKBACK_HTF - 1


def bot_is_on(server_seconds: int, hours: Optional[dict]) -> bool:
    """True se a quel momento il bot è acceso secondo l'orario indicato."""
    if hours is None:
        return True
    local = server_to_utc(server_seconds).astimezone(ZoneInfo(hours["timezone"]))
    return local.weekday() in hours["weekdays"] and hours["start_hour"] <= local.hour < hours["end_hour"]


def _server_date(server_seconds: int) -> date:
    return datetime.fromtimestamp(server_seconds, tz=timezone.utc).date()


class SymbolData:
    """Storico H1 e H4 di un simbolo, con spread e ATR già calcolati."""

    def __init__(
        self,
        symbol: str,
        ltf: pd.DataFrame,
        htf: pd.DataFrame,
        sym_info,
        fallback_spread_pct: float = 0.02,
        spread_add_points: Optional[float] = None,
    ):
        """
        ltf, htf: colonne time (secondi, ora del server), open, high, low, close,
        volume, spread (punti). Solo barre chiuse, in ordine di tempo.
        """
        self.symbol   = symbol
        self.sym_info = sym_info

        self.times = ltf["time"].to_numpy(dtype=np.int64)
        self.open  = ltf["open"].to_numpy(dtype=float)
        self.high  = ltf["high"].to_numpy(dtype=float)
        self.low   = ltf["low"].to_numpy(dtype=float)
        self.close = ltf["close"].to_numpy(dtype=float)

        if spread_add_points is None:
            spread_add_points = config.BT_SPREAD_ADD_POINTS.get(symbol, 0)
        self.spread_add = spread_add_points * sym_info.point
        self.spread = self._resolve_spread(ltf, sym_info.point, fallback_spread_pct, spread_add_points)
        self.atr    = self._atr(ltf)
        self.index  = {int(t): i for i, t in enumerate(self.times)}

        self.htf_times = htf["time"].to_numpy(dtype=np.int64)
        self._ltf_frame = self._strategy_frame(ltf)
        self._htf_frame = self._strategy_frame(htf)

    @staticmethod
    def _strategy_frame(df: pd.DataFrame) -> pd.DataFrame:
        """Stesse colonne di MarketData.get_ohlcv()."""
        frame = df[["open", "high", "low", "close", "volume"]].copy()
        frame.insert(0, "timestamp", pd.to_datetime(df["time"], unit="s"))
        return frame.reset_index(drop=True)

    @staticmethod
    def _resolve_spread(
        ltf: pd.DataFrame, point: float, fallback_pct: float, add_points: float = 0
    ) -> np.ndarray:
        """Spread in prezzo. Molte barre hanno 0, che significa dato mancante e non spread nullo."""
        points = ltf["spread"].astype(float).replace(0.0, np.nan).ffill()
        if points.notna().any():
            spread = (points.fillna(points.median()) + add_points) * point
        else:
            spread = ltf["close"].astype(float) * fallback_pct / 100
        return spread.to_numpy(dtype=float)

    @staticmethod
    def _atr(ltf: pd.DataFrame) -> np.ndarray:
        """Stessa formula e stesso periodo dell'ATR usato dal live per il trailing."""
        high, low, close = ltf["high"], ltf["low"], ltf["close"]
        tr = pd.concat([
            high - low,
            (high - close.shift()).abs(),
            (low  - close.shift()).abs(),
        ], axis=1).max(axis=1)
        return tr.ewm(span=config.STRAT_TREND["atr_period"], adjust=False).mean().to_numpy()

    def windows_before(self, i: int) -> Optional[tuple[pd.DataFrame, pd.DataFrame]]:
        """
        Barre H1 e H4 già chiuse quando appare la barra i, o None durante il riscaldamento.
        Una H4 conta solo se è finita: mai candele parziali né dati futuri.
        """
        closed_htf = int(np.searchsorted(self.htf_times, self.times[i] - _H4_SECONDS, side="right"))
        if i < LTF_WINDOW or closed_htf < HTF_WINDOW:
            return None
        return (
            self._ltf_frame.iloc[i - LTF_WINDOW:i].reset_index(drop=True),
            self._htf_frame.iloc[closed_htf - HTF_WINDOW:closed_htf].reset_index(drop=True),
        )


@dataclass
class SimTrade:
    """Trade chiuso. Gli importi sono nella valuta del conto, le uscite come nel live."""
    symbol:           str
    strategy_name:    str
    direction:        str    # "BUY" | "SELL"
    regime:           str
    entry_price:      float  # Prezzo di esecuzione, spread e slippage inclusi
    signal_price:     float  # Close della barra del segnale
    stop_loss:        float  # SL iniziale, non cambia
    take_profit:      float
    volume:           float
    entry_time:       datetime
    exit_time:        datetime
    exit_price:       float
    exit_reason:      str    # take_profit | stop_loss | trailing_stop | end_of_data
    gross_pnl:        float
    swap:             float
    commission:       float
    pnl:              float  # Netto
    risk_budget:      float
    risk_amount:      float  # Perdita prevista allo SL con volume e prezzo reali
    r_multiple:       float  # Netto, sul rischio monetario iniziale
    r_gross:          float
    balance_at_entry: float
    spread_cost:      float
    slippage_cost:    float
    bars_held:        int
    confidence:       float
    trade_quality:    float = 0.0
    risk_score:       float = 0.0
    trend_score:      float = 0.0
    momentum_score:   float = 0.0
    volume_score:     float = 0.0
    structure_score:  float = 0.0
    volatility_score: float = 0.0

    @property
    def was_winner(self) -> bool:
        return self.pnl > 0


@dataclass
class _Position:
    signal:           object
    symbol:           str
    is_buy:           bool
    volume:           float
    entry:            float
    initial_sl:       float
    sl:               float
    tp:               float
    risk_amount:      float
    margin:           float
    entry_spread:     float
    entry_slippage:   float
    entry_time:       datetime
    balance_at_entry: float
    ticket:           int
    swap:             float = 0.0
    commission:       float = 0.0
    bars_held:        int = 0

    @property
    def stop_moved(self) -> bool:
        return self.sl != self.initial_sl


@dataclass
class EquityPoint:
    time:       datetime
    balance:    float
    equity:     float  # A fine barra
    equity_low: float  # Col prezzo più sfavorevole della barra


@dataclass
class SimResult:
    initial_balance: float
    final_balance:   float
    trades:          list[SimTrade] = field(default_factory=list)
    equity_curve:    list[EquityPoint] = field(default_factory=list)
    rejections:      Counter = field(default_factory=Counter)  # Motivo → segnali scartati
    blocked_hours:   Counter = field(default_factory=Counter)  # Blocco → ore senza nuove entrate
    halted_at:       Optional[datetime] = None
    halt_reason:     Optional[str] = None
    m1_resolved:     int = 0
    m1_missing:      int = 0


class _InMemoryTracker(PerformanceTracker):
    """Parte vuoto e non tocca il disco: lo storico live sarebbe informazione dal futuro."""

    def _save_state(self) -> None:
        pass

    def _load_state(self) -> None:
        pass


class _CountingRiskManager(RiskManager):
    """Conta i rifiuti: le strategie li registrano solo nel log."""

    def __init__(self, rejections: Counter, clock: Callable[[], datetime], profit_calc: Callable):
        super().__init__(clock=clock, profit_calc=profit_calc)
        self._rejections = rejections

    def compute_trade_setup(self, *args, **kwargs):
        setup = super().compute_trade_setup(*args, **kwargs)
        if not setup.approved:
            self._rejections[_reason_key(setup.rejection_reason)] += 1
        return setup


def _reason_key(reason: Optional[str]) -> str:
    """Toglie i numeri dal motivo, così i rifiuti dello stesso tipo si sommano."""
    return re.sub(r"_?-?\d+(\.\d+)?%?(pct)?", "", reason or "unknown")


class PortfolioSimulator:

    def __init__(
        self,
        data: dict[str, SymbolData],
        initial_balance: float,
        strategy_blocks: Optional[list[dict]] = None,
        m1_fetcher: Optional[Callable[[str, int], Optional[np.ndarray]]] = None,
        strategy_manager_factory: Optional[Callable] = None,
        slippage_spread_mult: Optional[float] = None,
        fx: Optional[HistoricalFx] = None,
        active_periods: Optional[list[tuple[datetime, datetime]]] = None,
    ):
        """
        strategy_blocks : parametri delle strategie, di default quelli di config.py
        m1_fetcher      : (simbolo, inizio dell'ora) → candele M1 di quell'ora o None
        fx              : cambio storico; senza, gli importi usano il cambio di oggi
        active_periods  : intervalli UTC (inizio, fine) in cui il bot era acceso
        """
        if initial_balance <= 0:
            raise ValueError("initial_balance deve essere maggiore di zero")

        self._data    = data
        self._initial = initial_balance
        self._blocks  = strategy_blocks if strategy_blocks is not None else config.get_all_strategies()
        self._params  = {block["name"]: block for block in self._blocks}
        self._m1      = m1_fetcher
        self._factory = strategy_manager_factory or StrategyManager
        self._slip    = (
            slippage_spread_mult if slippage_spread_mult is not None
            else config.BT_SLIPPAGE_SPREAD_MULT
        )
        self._fx = fx
        self._server_time = 0
        self._hours = config.BT_OPERATING_HOURS
        self._periods = active_periods

    def _is_on(self, server_seconds: int) -> bool:
        if self._periods is None:
            return bot_is_on(server_seconds, self._hours)
        moment = server_to_utc(server_seconds)
        return any(start <= moment < end for start, end in self._periods)

    def _can_enter(self, server_seconds: int) -> bool:
        """Un bot appena acceso vede chiudersi la candela solo dall'ora dopo l'accensione."""
        if self._periods is None:
            return bot_is_on(server_seconds - _HOUR, self._hours)
        moment = server_to_utc(server_seconds)
        return any(start < moment < end for start, end in self._periods)

    # ─── Ciclo principale ─────────────────────────────────────────

    def run(
        self,
        start_time: Optional[int] = None,
        end_time:   Optional[int] = None,
    ) -> SimResult:
        """Simula le barre con start_time <= tempo < end_time (secondi, ora del server)."""
        self._balance   = self._initial
        self._now       = datetime.now(tz=timezone.utc)
        self._positions: list[_Position] = []
        self._marks:     dict[str, tuple[float, float]] = {}  # simbolo → (bid, spread)
        self._next_ticket = 1
        self._warned_swap: set[str] = set()
        self._result = SimResult(initial_balance=self._initial, final_balance=self._initial)

        self._risk = _CountingRiskManager(self._result.rejections, lambda: self._now, self._profit)
        cfg = config.build_strategy_config(config.STRAT_TREND)
        self._tracker = _InMemoryTracker(cfg)
        self._manager = self._factory(self._risk, self._tracker, self._blocks)

        times = self._timeline(start_time, end_time)
        previous_time: Optional[int] = None

        for t in times:
            self._now = server_to_utc(t)
            self._server_time = t
            bars = {
                symbol: data.index[t]
                for symbol, data in self._data.items()
                if t in data.index
            }
            if previous_time is not None:
                self._charge_rollovers(previous_time, t)
            previous_time = t

            for symbol, i in bars.items():
                data = self._data[symbol]
                self._marks[symbol] = (float(data.open[i]), float(data.spread[i]))

            if self._is_on(t):
                self._risk.update_account(self._balance, equity=self._equity())
                block_reason = self._risk.entry_block_reason()
                if block_reason:
                    self._result.blocked_hours[_reason_key(block_reason)] += 1
                    self._note_halt()
                elif self._can_enter(t):
                    self._scan_entries(t, bars)

            for position in list(self._positions):
                i = bars.get(position.symbol)
                if i is not None:
                    self._process_bar(position, i)

            self._finish_bar(bars)

        if times:
            self._close_remaining(times[-1])

        self._result.final_balance = round(self._balance, 2)
        return self._result

    def _profit(
        self, order_type: int, symbol: str, volume: float, price_open: float, price_close: float
    ) -> Optional[float]:
        """Profitto nella valuta del conto, col cambio di allora se disponibile."""
        if self._fx is None:
            return mt5.order_calc_profit(order_type, symbol, volume, price_open, price_close)
        return self._fx.profit(
            self._data[symbol].sym_info, order_type, volume, price_open, price_close, self._server_time
        )

    def _timeline(self, start_time: Optional[int], end_time: Optional[int]) -> list[int]:
        times = set()
        for data in self._data.values():
            selected = data.times
            if start_time is not None:
                selected = selected[selected >= start_time]
            if end_time is not None:
                selected = selected[selected < end_time]
            times.update(int(t) for t in selected)
        return sorted(times)

    def _note_halt(self) -> None:
        account = self._risk.account
        if account.halt_reason and self._result.halted_at is None:
            self._result.halted_at   = self._now
            self._result.halt_reason = account.halt_reason

    # ─── Nuove entrate (stessi passi di main.py) ──────────────────

    def _scan_entries(self, t: int, bars: dict[str, int]) -> None:
        open_count = len(self._positions)
        if open_count >= config.MAX_OPEN_TRADES:
            return

        for symbol in self._data:
            i = bars.get(symbol)
            if i is None:
                continue
            data = self._data[symbol]
            windows = data.windows_before(i)
            if windows is None:
                continue
            df_ltf, df_htf = windows

            open_price = float(data.open[i])
            spread     = float(data.spread[i])
            open_dicts = [self._position_dict(p) for p in self._positions]

            signals = self._manager.get_signals(
                symbol=symbol,
                df_ltf=df_ltf,
                df_htf=df_htf,
                spread_pct=round(spread / (open_price + spread) * 100, 5),
                open_positions=open_dicts,
                total_open_count=open_count,
                current_time=self._now,
            )

            active_keys = {(p["symbol"], p["strategy"]) for p in open_dicts}
            symbol_open_count = sum(1 for p in open_dicts if p["symbol"] == symbol)

            for signal in signals:
                key = (symbol, signal.strategy_name)
                if key in active_keys:
                    continue
                if open_count >= config.MAX_OPEN_TRADES:
                    self._result.rejections["max_open_trades"] += 1
                    continue
                if symbol_open_count >= config.max_positions_for(symbol):
                    self._result.rejections["max_positions_per_symbol"] += 1
                    continue
                if self._open_position(signal, data, open_price, spread):
                    active_keys.add(key)
                    open_count += 1
                    symbol_open_count += 1

    @staticmethod
    def _position_dict(position: _Position) -> dict:
        return {
            "ticket":   position.ticket,
            "symbol":   position.symbol,
            "type":     "long" if position.is_buy else "short",
            "volume":   position.volume,
            "strategy": position.signal.strategy_name,
        }

    def _open_position(self, signal, data: SymbolData, open_bid: float, spread: float) -> bool:
        symbol   = data.symbol
        sym_info = data.sym_info
        is_buy   = signal.direction.lower() == "buy"
        price    = open_bid + spread if is_buy else open_bid
        slippage = spread * self._slip
        fill     = price + slippage if is_buy else price - slippage

        def rejected(reason: Optional[str]) -> bool:
            self._result.rejections[_reason_key(reason)] += 1
            return False

        check = self._risk.check_execution_at_price(
            symbol, is_buy, price, signal.volume, signal.stop_loss, signal.risk_budget, sym_info
        )
        if not check.approved:
            return rejected(check.rejection_reason)

        min_distance = sym_info.trade_stops_level * sym_info.point
        if abs(price - signal.stop_loss) < min_distance:
            return rejected("stop_too_close")
        tp_valid = signal.take_profit > price + min_distance if is_buy \
            else signal.take_profit < price - min_distance
        if not tp_valid:
            return rejected("invalid_take_profit")

        # Oltre la tolleranza il live chiude subito la posizione: qui non si apre
        risk_amount = monetary_risk(symbol, is_buy, check.volume, fill, signal.stop_loss, self._profit)
        if risk_amount is None:
            return rejected("order_calc_profit_unavailable")
        if risk_amount > signal.risk_budget * (1 + config.FILL_RISK_TOLERANCE_PCT / 100):
            return rejected("fill_risk_over_limit")

        order_type = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL
        margin = mt5.order_calc_margin(order_type, symbol, check.volume, fill)
        if margin is None:
            return rejected("order_calc_margin_unavailable")
        if sum(p.margin for p in self._positions) + margin > self._equity():
            return rejected("not_enough_margin")

        commission_per_side = config.BT_COMMISSION_PER_LOT_SIDE.get(symbol, 0.0) * check.volume
        self._positions.append(_Position(
            signal=signal,
            symbol=symbol,
            is_buy=is_buy,
            volume=check.volume,
            entry=fill,
            initial_sl=signal.stop_loss,
            sl=signal.stop_loss,
            tp=signal.take_profit,
            risk_amount=risk_amount,
            margin=margin,
            entry_spread=spread,
            entry_slippage=slippage,
            entry_time=self._now,
            balance_at_entry=self._balance,
            ticket=self._next_ticket,
            commission=commission_per_side * 2,
        ))
        self._next_ticket += 1
        return True

    # ─── Gestione delle posizioni ─────────────────────────────────

    def _process_bar(self, position: _Position, i: int) -> None:
        data = self._data[position.symbol]
        position.bars_held += 1
        atr = float(data.atr[i - 1]) if i > 0 else 0.0

        for bar in self._intrabar_path(position, data, i):
            if self._step(position, bar, atr, float(data.spread[i])):
                return

    def _intrabar_path(self, position: _Position, data: SymbolData, i: int) -> list[tuple]:
        """Candele M1 se la barra H1 è decisiva per la posizione, altrimenti la H1 stessa."""
        spread = float(data.spread[i])
        t      = int(data.times[i])
        h1_bar = (t, float(data.open[i]), float(data.high[i]), float(data.low[i]), float(data.close[i]), 0.0)

        if not self._bar_is_decisive(position, h1_bar, spread):
            return [h1_bar]

        rates = self._m1(position.symbol, t) if self._m1 else None
        if rates is None or len(rates) == 0:
            self._result.m1_missing += 1
            return [h1_bar]

        # M1 incomplete: se non coprono i massimi e minimi della H1 non sono affidabili
        if rates["low"].min() > h1_bar[3] + spread or rates["high"].max() < h1_bar[2] - spread:
            self._result.m1_missing += 1
            return [h1_bar]

        self._result.m1_resolved += 1
        # Spread 0 significa dato mancante: _step usa quello della barra H1, già corretto
        return [
            (int(r["time"]), float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]),
             float(r["spread"]) * data.sym_info.point + data.spread_add if r["spread"] > 0 else 0.0)
            for r in rates
        ]

    def _bar_is_decisive(self, position: _Position, bar: tuple, spread: float) -> bool:
        """La barra può far scattare un'uscita, il break-even o il trailing?"""
        _, _, high, low, _, _ = bar
        if position.is_buy:
            favourable = high - position.entry
            touches = low <= position.sl or high >= position.tp
        else:
            favourable = position.entry - (low + spread)
            touches = high + spread >= position.sl or low + spread <= position.tp
        if touches:
            return True
        params  = self._params.get(position.signal.strategy_name, config.STRAT_TREND)
        trigger = min(params.get("breakeven_r", 1.0), params.get("trailing_start_r", 2.0))
        return favourable >= trigger * abs(position.entry - position.initial_sl)

    def _step(self, position: _Position, bar: tuple, atr: float, h1_spread: float) -> bool:
        """Applica una candela alla posizione. Restituisce True se la posizione si chiude."""
        t, open_bid, high_bid, low_bid, close_bid, bar_spread = bar
        spread   = bar_spread if bar_spread > 0 else h1_spread
        slippage = spread * self._slip

        if position.is_buy:
            open_px, high_px, low_px, close_px = open_bid, high_bid, low_bid, close_bid
            stop_gap = open_px <= position.sl
            tp_gap   = open_px >= position.tp
            stop_hit = low_px  <= position.sl
            tp_hit   = high_px >= position.tp
        else:
            open_px, high_px, low_px, close_px = (
                open_bid + spread, high_bid + spread, low_bid + spread, close_bid + spread
            )
            stop_gap = open_px >= position.sl
            tp_gap   = open_px <= position.tp
            stop_hit = high_px >= position.sl
            tp_hit   = low_px  <= position.tp

        reason = "trailing_stop" if position.stop_moved else "stop_loss"
        direction = -1 if position.is_buy else 1  # Lo slippage sullo stop è sempre sfavorevole

        if stop_gap:
            self._close(position, open_px + direction * slippage, reason, t, slippage)
            return True
        if tp_gap:
            self._close(position, position.tp, "take_profit", t, 0.0)
            return True
        if stop_hit:  # Anche se nella stessa candela è stato toccato il TP
            self._close(position, position.sl + direction * slippage, reason, t, slippage)
            return True
        if tp_hit:
            self._close(position, position.tp, "take_profit", t, 0.0)
            return True

        if not self._is_on(t):
            return False

        params = self._params.get(position.signal.strategy_name, config.STRAT_TREND)
        move = compute_sl_move(
            is_buy=position.is_buy,
            price_open=position.entry,
            initial_sl=position.initial_sl,
            current_sl=position.sl,
            current_price=close_px,
            atr=atr,
            strat_params=params,
            sym_info=self._data[position.symbol].sym_info,
        )
        if move is not None:
            position.sl = move.target
        return False

    def _close(
        self,
        position: _Position,
        exit_price: float,
        reason: str,
        server_time: int,
        exit_slippage: float,
    ) -> None:
        order_type = mt5.ORDER_TYPE_BUY if position.is_buy else mt5.ORDER_TYPE_SELL
        gross = self._profit(order_type, position.symbol, position.volume, position.entry, exit_price)
        if gross is None:
            raise RuntimeError(
                f"MT5 non è riuscito a calcolare il PnL per {position.symbol}: {mt5.last_error()}"
            )

        net = gross + position.swap - position.commission
        self._balance += net
        self._positions.remove(position)

        stop_distance = abs(position.entry - position.initial_sl)
        value_per_price = position.risk_amount / stop_distance if stop_distance > 0 else 0.0
        signal = position.signal

        trade = SimTrade(
            symbol=position.symbol,
            strategy_name=signal.strategy_name,
            direction="BUY" if position.is_buy else "SELL",
            regime=signal.regime,
            entry_price=position.entry,
            signal_price=signal.entry_price,
            stop_loss=position.initial_sl,
            take_profit=position.tp,
            volume=position.volume,
            entry_time=position.entry_time,
            exit_time=server_to_utc(server_time),
            exit_price=exit_price,
            exit_reason=reason,
            gross_pnl=round(gross, 2),
            swap=round(position.swap, 2),
            commission=round(position.commission, 2),
            pnl=round(net, 2),
            risk_budget=signal.risk_budget,
            risk_amount=position.risk_amount,
            r_multiple=round(net / position.risk_amount, 3),
            r_gross=round(gross / position.risk_amount, 3),
            balance_at_entry=position.balance_at_entry,
            spread_cost=round(position.entry_spread * value_per_price, 2),
            slippage_cost=round((position.entry_slippage + exit_slippage) * value_per_price, 2),
            bars_held=position.bars_held,
            confidence=signal.confidence,
            trade_quality=signal.trade_quality,
            risk_score=signal.risk_score,
            trend_score=signal.trend_score,
            momentum_score=signal.momentum_score,
            volume_score=signal.volume_score,
            structure_score=signal.structure_score,
            volatility_score=signal.volatility_score,
        )
        self._result.trades.append(trade)

        self._risk.update_after_trade(was_winner=net > 0)
        self._tracker.record_trade(self._tracker_record(trade), self._balance)

    def _tracker_record(self, trade: SimTrade) -> TradeRecord:
        return TradeRecord(
            trade_id=str(len(self._result.trades)),
            symbol=trade.symbol,
            direction=trade.direction,
            regime=trade.regime,
            strategy=trade.strategy_name,
            entry_price=trade.entry_price,
            exit_price=trade.exit_price,
            position_size=trade.volume,
            stop_loss=trade.stop_loss,
            take_profit=trade.take_profit,
            pnl=trade.pnl,
            pnl_pct=trade.pnl / trade.balance_at_entry,
            r_multiple=trade.r_multiple,
            duration_bars=trade.bars_held,
            entry_time=trade.entry_time.isoformat(),
            exit_time=trade.exit_time.isoformat(),
            confidence=trade.confidence,
            trade_quality=trade.trade_quality,
            risk_score=trade.risk_score,
            trend_score=trade.trend_score,
            momentum_score=trade.momentum_score,
            volume_score=trade.volume_score,
            structure_score=trade.structure_score,
            volatility_score=trade.volatility_score,
            was_winner=trade.was_winner,
            exit_reason=trade.exit_reason,
        )

    # ─── Swap ─────────────────────────────────────────────────────

    def _charge_rollovers(self, previous_time: int, t: int) -> None:
        """Addebita lo swap di ogni mezzanotte del server passata tra le due barre."""
        if not self._positions:
            return
        day = _server_date(previous_time)
        last_day = _server_date(t)
        while day < last_day:
            if day.weekday() < 5:
                for position in self._positions:
                    position.swap += self._nightly_swap(position, day)
            day += timedelta(days=1)

    def _nightly_swap(self, position: _Position, day: date) -> float:
        info = self._data[position.symbol].sym_info
        rate = info.swap_long if position.is_buy else info.swap_short
        mode = info.swap_mode
        price = position.entry

        if mode == mt5.SYMBOL_SWAP_MODE_DISABLED or rate == 0:
            return 0.0
        if mode == mt5.SYMBOL_SWAP_MODE_POINTS:
            move = abs(rate) * info.point
        elif mode == mt5.SYMBOL_SWAP_MODE_INTEREST_OPEN:
            move = price * abs(rate) / 100 / 360
        elif mode == mt5.SYMBOL_SWAP_MODE_CURRENCY_DEPOSIT:
            return self._swap_multiplier(info, day) * rate * position.volume
        else:
            if position.symbol not in self._warned_swap:
                self._warned_swap.add(position.symbol)
                logger.error("%s: modalità swap %s non simulata", position.symbol, mode)
            return 0.0

        value = self._profit(mt5.ORDER_TYPE_BUY, position.symbol, position.volume, price, price + move)
        if value is None:
            raise RuntimeError(f"Swap non calcolabile per {position.symbol}: {mt5.last_error()}")
        return self._swap_multiplier(info, day) * (value if rate > 0 else -value)

    @staticmethod
    def _swap_multiplier(info, day: date) -> int:
        """Il giorno indicato dal simbolo sconta 3 notti. MT5 numera i giorni da domenica = 0."""
        return 3 if (day.weekday() + 1) % 7 == info.swap_rollover3days else 1

    # ─── Conto ────────────────────────────────────────────────────

    def _floating(self, position: _Position, bid: float, spread: float) -> float:
        close_price = bid if position.is_buy else bid + spread
        order_type = mt5.ORDER_TYPE_BUY if position.is_buy else mt5.ORDER_TYPE_SELL
        profit = self._profit(order_type, position.symbol, position.volume, position.entry, close_price)
        if profit is None:
            raise RuntimeError(
                f"MT5 non è riuscito a calcolare il PnL per {position.symbol}: {mt5.last_error()}"
            )
        return profit + position.swap - position.commission

    def _equity(self) -> float:
        equity = self._balance
        for position in self._positions:
            bid, spread = self._marks[position.symbol]
            equity += self._floating(position, bid, spread)
        return equity

    def _equity_low(self, bars: dict[str, int]) -> float:
        """Equity col prezzo peggiore di ogni posizione rimasta aperta in questa barra."""
        equity = self._balance
        for position in self._positions:
            i = bars.get(position.symbol)
            if i is None:
                bid, spread = self._marks[position.symbol]
            else:
                data = self._data[position.symbol]
                spread = float(data.spread[i])
                bid = float(data.low[i]) if position.is_buy else float(data.high[i])
            equity += self._floating(position, bid, spread)
        return equity

    def _finish_bar(self, bars: dict[str, int]) -> None:
        for symbol, i in bars.items():
            data = self._data[symbol]
            self._marks[symbol] = (float(data.close[i]), float(data.spread[i]))

        # I limiti del live scattano al secondo: prima si valuta il punto peggiore
        equity_low = self._equity_low(bars)
        equity = self._equity()
        if self._is_on(self._server_time):
            self._risk.update_account(self._balance, equity=equity_low)
            self._risk.entry_block_reason()
            self._note_halt()
            self._risk.update_account(self._balance, equity=equity)
        self._result.equity_curve.append(EquityPoint(
            time=self._now,
            balance=round(self._balance, 2),
            equity=round(equity, 2),
            equity_low=round(min(equity_low, equity), 2),
        ))

    def _close_remaining(self, last_time: int) -> None:
        """Fine dei dati: si chiude al mercato per avere il risultato di ogni posizione."""
        for position in list(self._positions):
            bid, spread = self._marks[position.symbol]
            slippage = spread * self._slip
            price = bid - slippage if position.is_buy else bid + spread + slippage
            self._close(position, price, "end_of_data", last_time, slippage)
        if self._result.equity_curve:
            point = self._result.equity_curve[-1]
            point.balance = round(self._balance, 2)
            point.equity  = round(self._balance, 2)
