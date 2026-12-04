"""
execution/broker_connector.py
==============================
Low-level interface to MetaTrader 5.

Every interaction with the MT5 terminal is centralised here so the
rest of the codebase remains broker-agnostic.  Replacing this module
is all that would be required to switch to a different broker API.

Public functions
----------------
connect()              – Initialise and log-in to MT5.
disconnect()           – Shut down the MT5 connection gracefully.
get_price()            – Return the current Bid/Ask for a symbol.
open_trade()           – Validate, send and verify a market order.
modify_sl()            – Update the stop-loss of an open position.
get_positions()        – Positions opened by this bot ([] on failure).
fetch_positions()      – Same, but None when MT5 cannot answer.
close_trade()          – Close a specific open position at market.
emergency_close()      – Close a position that cannot be protected.
summarize_position()   – Net result of a position, from all its deals.

Tempi MT5
---------
I tempi di deal e tick sono espressi nell'ora del server del broker, non in
UTC, anche se hanno la forma di un timestamp Unix. Vedi estimate_server_offset().
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

import MetaTrader5 as mt5

import config
from risk.sizing import floor_volume, monetary_risk, normalize_price
from utils.logger import get_logger

logger = get_logger(__name__)

# Bit di symbol_info.filling_mode: il pacchetto Python non esporta queste costanti
_SYMBOL_FILLING_FOK = 1
_SYMBOL_FILLING_IOC = 2

_ORDER_CHECK_OK = (0, mt5.TRADE_RETCODE_DONE)
_SEND_OK = (
    mt5.TRADE_RETCODE_DONE,
    mt5.TRADE_RETCODE_DONE_PARTIAL,
    mt5.TRADE_RETCODE_PLACED,
)
# Esito sconosciuto: l'ordine può essere stato eseguito comunque
_SEND_UNCERTAIN = (mt5.TRADE_RETCODE_TIMEOUT, mt5.TRADE_RETCODE_ERROR)

STATUS_OPENED           = "opened"            # Posizione verificata e protetta
STATUS_REJECTED         = "rejected"          # Nessuna posizione aperta
STATUS_UNVERIFIED       = "unverified"        # Eseguito, posizione non ancora visibile
STATUS_EMERGENCY_CLOSED = "emergency_closed"  # Aperta e richiusa subito
STATUS_UNPROTECTED      = "unprotected"       # Aperta, chiusura di emergenza fallita


@dataclass
class OrderResult:
    """Esito di open_trade(). Se ticket != 0 una posizione esiste o è esistita."""
    status:           str
    ticket:           int = 0
    requested_price:  float = 0.0
    requested_volume: float = 0.0
    fill_price:       float = 0.0
    filled_volume:    float = 0.0
    spread:           float = 0.0
    risk_amount:      Optional[float] = None
    reason:           Optional[str] = None


@dataclass
class PositionSummary:
    """Risultato di una posizione, aggregato su tutti i suoi deal."""
    position_id:     int
    symbol:          str
    entry_volume:    float
    closed_volume:   float
    avg_entry_price: float
    avg_exit_price:  float
    gross_profit:    float
    commission:      float
    swap:            float
    fee:             float
    open_time:       int             # Ora del server
    close_time:      int             # Ora del server, 0 se non ci sono uscite
    close_reason:    Optional[int]   # DEAL_REASON_* dell'ultima uscita

    @property
    def net_profit(self) -> float:
        return self.gross_profit + self.commission + self.swap + self.fee

    @property
    def is_closed(self) -> bool:
        return self.closed_volume >= self.entry_volume - 1e-8


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------

def connect() -> bool:
    """
    Initialise the MT5 terminal and authenticate with the configured
    demo account credentials.

    Returns
    -------
    bool
        True if the connection and login succeeded, False otherwise.
    """
    logger.info("Connecting to MetaTrader 5 terminal …")

    if not mt5.initialize():
        logger.error("mt5.initialize() failed – error: %s", mt5.last_error())
        return False

    # If credentials are provided, perform an explicit login
    if config.MT5_LOGIN and config.MT5_PASSWORD and config.MT5_SERVER:
        authorised = mt5.login(
            login=config.MT5_LOGIN,
            password=config.MT5_PASSWORD,
            server=config.MT5_SERVER,
        )
        if not authorised:
            logger.error(
                "MT5 login failed for account %s – error: %s",
                config.MT5_LOGIN,
                mt5.last_error(),
            )
            mt5.shutdown()
            return False
        logger.info("Logged in to account %s on %s", config.MT5_LOGIN, config.MT5_SERVER)
    else:
        logger.warning(
            "No login credentials set in config.py – using currently open terminal session."
        )

    account_info = mt5.account_info()
    if account_info:
        logger.info(
            "Account: %s | Balance: %.2f %s | Leverage: 1:%s",
            account_info.login,
            account_info.balance,
            account_info.currency,
            account_info.leverage,
        )
    return True


def disconnect() -> None:
    """Shut down the MT5 connection."""
    mt5.shutdown()
    logger.info("MT5 connection closed.")


# ---------------------------------------------------------------------------
# Market data helpers
# ---------------------------------------------------------------------------

def get_price(symbol: str) -> Optional[dict]:
    """
    Return the current Bid and Ask prices for *symbol*.

    Parameters
    ----------
    symbol : str
        E.g. ``"EURUSD"``.

    Returns
    -------
    dict or None
        ``{"bid": float, "ask": float}`` or None on error.
    """
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        logger.error("Could not retrieve tick for %s – error: %s", symbol, mt5.last_error())
        return None
    return {"bid": tick.bid, "ask": tick.ask}


def get_account_balance() -> float:
    """Return the current account balance, or 0.0 on failure."""
    info = mt5.account_info()
    if info is None:
        logger.error("Could not retrieve account info – error: %s", mt5.last_error())
        return 0.0
    return info.balance


def get_account_equity() -> float:
    """Return the current account equity, or 0.0 on failure."""
    info = mt5.account_info()
    if info is None:
        return 0.0
    return info.equity


# ---------------------------------------------------------------------------
# Order execution
# ---------------------------------------------------------------------------

def select_filling_mode(sym_info) -> Optional[int]:
    """Modalità di riempimento supportata dal simbolo; None se nessuna è usabile."""
    if sym_info.filling_mode & _SYMBOL_FILLING_IOC:
        return mt5.ORDER_FILLING_IOC
    if sym_info.filling_mode & _SYMBOL_FILLING_FOK:
        return mt5.ORDER_FILLING_FOK
    # RETURN è vietato con l'esecuzione a mercato
    if sym_info.trade_exemode != mt5.SYMBOL_TRADE_EXECUTION_MARKET:
        return mt5.ORDER_FILLING_RETURN
    return None


def _normalize_order(
    is_buy: bool, volume: float, sl: Optional[float], tp: Optional[float], sym_info, tick
) -> tuple[float, float, float, Optional[str]]:
    """Porta volume e prezzi ai passi del simbolo e ne verifica i vincoli."""
    if not sl or sl <= 0:
        return 0.0, 0.0, 0.0, "missing_stop_loss"
    if sym_info.volume_step <= 0:
        return 0.0, 0.0, 0.0, "invalid_volume_step"

    volume = floor_volume(volume, sym_info.volume_step)
    if volume < sym_info.volume_min - 1e-8:
        return 0.0, 0.0, 0.0, "volume_below_min"
    if volume > sym_info.volume_max + 1e-8:
        return 0.0, 0.0, 0.0, "volume_above_max"

    tick_size = sym_info.trade_tick_size
    sl = normalize_price(sl, tick_size, sym_info.digits)
    tp = normalize_price(tp, tick_size, sym_info.digits) if tp else 0.0

    # SL e TP di un BUY scattano sul bid, quelli di un SELL sull'ask
    trigger  = tick.bid if is_buy else tick.ask
    min_dist = sym_info.trade_stops_level * sym_info.point
    sl_dist  = trigger - sl if is_buy else sl - trigger
    if sl_dist <= 0 or sl_dist < min_dist:
        return 0.0, 0.0, 0.0, "stop_loss_too_close"
    if tp:
        tp_dist = tp - trigger if is_buy else trigger - tp
        if tp_dist <= 0 or tp_dist < min_dist:
            return 0.0, 0.0, 0.0, "take_profit_too_close"

    return volume, sl, tp, None


def open_trade(
    symbol: str,
    order_type: str,
    volume: float,
    sl: float,
    tp: float = 0.0,
    max_risk: Optional[float] = None,
) -> OrderResult:
    """
    Invia un ordine a mercato e verifica la posizione risultante.

    Il controllo finale è sulla posizione reale: prezzo e volume eseguiti,
    SL e TP presenti, rischio entro max_risk più FILL_RISK_TOLERANCE_PCT.
    Una posizione che non rispetta questi vincoli viene chiusa subito.
    Un invio con esito incerto non viene ripetuto, per non duplicare l'ordine.
    """
    def rejected(reason: str, **fields) -> OrderResult:
        logger.error("Ordine rifiutato | %s %s %.2f lotti — %s", order_type, symbol, volume, reason)
        return OrderResult(STATUS_REJECTED, reason=reason, requested_volume=volume, **fields)

    side = order_type.upper()
    if side not in ("BUY", "SELL"):
        return rejected("unknown_order_type")
    is_buy = side == "BUY"

    sym_info = mt5.symbol_info(symbol)
    tick     = mt5.symbol_info_tick(symbol)
    if sym_info is None or tick is None or tick.bid <= 0 or tick.ask < tick.bid:
        return rejected("market_data_unavailable")

    normalized_volume, sl, tp, reason = _normalize_order(is_buy, volume, sl, tp, sym_info, tick)
    if reason:
        return rejected(reason)
    volume = normalized_volume

    filling = select_filling_mode(sym_info)
    if filling is None:
        return rejected("no_supported_filling_mode")

    known_positions = fetch_positions()
    if known_positions is None:
        return rejected("positions_unavailable")
    known_tickets = {p.ticket for p in known_positions}

    price  = tick.ask if is_buy else tick.bid
    spread = tick.ask - tick.bid
    request = {
        "action":       mt5.TRADE_ACTION_DEAL,
        "symbol":       symbol,
        "volume":       volume,
        "type":         mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL,
        "price":        price,
        "sl":           sl,
        "tp":           tp,
        "deviation":    config.SLIPPAGE,
        "magic":        config.MAGIC_NUMBER,
        "comment":      config.ORDER_COMMENT,
        "type_time":    mt5.ORDER_TIME_GTC,
        "type_filling": filling,
    }

    check = mt5.order_check(request)
    if check is None:
        return rejected("order_check_unavailable", requested_price=price, spread=spread)
    if check.retcode not in _ORDER_CHECK_OK:
        return rejected(
            f"order_check_{check.retcode}_{check.comment}",
            requested_price=price, spread=spread,
        )

    result = mt5.order_send(request)

    position = None
    if result is None or result.retcode in _SEND_UNCERTAIN:
        code = result.retcode if result else mt5.last_error()
        logger.critical(
            "Esito ordine incerto | %s %s %.2f lotti — %s: cerco la posizione su MT5",
            side, symbol, volume, code,
        )
        position = _wait_for_new_position(symbol, is_buy, known_tickets)
        if position is None:
            return rejected(f"order_outcome_unknown_{code}", requested_price=price, spread=spread)
        ticket = position.ticket
    elif result.retcode in _SEND_OK:
        ticket   = _position_id_from_result(result)
        position = _wait_for_position(ticket)
    else:
        return rejected(
            f"order_send_{result.retcode}_{result.comment}",
            requested_price=price, spread=spread,
        )

    order = OrderResult(
        STATUS_UNVERIFIED, ticket=ticket,
        requested_price=price, requested_volume=volume, spread=spread,
    )
    if position is None:
        # Può essere già stata chiusa: la riconciliazione risolve dai deal
        order.reason = "position_not_visible_after_fill"
        logger.critical(
            "%s ticket=%d: ordine eseguito ma posizione non visibile", symbol, ticket
        )
        return order

    order.fill_price    = position.price_open
    order.filled_volume = position.volume
    order.risk_amount   = monetary_risk(
        symbol, is_buy, position.volume, position.price_open, sl
    )
    _secure_position(order, position, is_buy, sl, tp, max_risk, sym_info)

    slippage = position.price_open - price if is_buy else price - position.price_open
    logger.info(
        "TRADE OPENED | %s %s | ticket=%s stato=%s | volume %.2f→%.2f | prezzo %.5f→%.5f "
        "(slippage %.5f, spread %.5f) | SL %.5f TP %.5f | rischio=%s max=%s",
        side, symbol, ticket, order.status, volume, position.volume, price, position.price_open,
        slippage, spread, sl, tp,
        "n/d" if order.risk_amount is None else f"{order.risk_amount:.2f}",
        "n/d" if max_risk is None else f"{max_risk:.2f}",
    )
    return order


def _secure_position(
    order: OrderResult, position, is_buy: bool, sl: float, tp: float,
    max_risk: Optional[float], sym_info,
) -> None:
    """Applica le regole di sicurezza alla posizione appena aperta."""
    problem = None
    if max_risk is not None:
        limit = max_risk * (1 + config.FILL_RISK_TOLERANCE_PCT / 100)
        if order.risk_amount is None:
            problem = "risk_not_computable_after_fill"
        elif order.risk_amount > limit:
            problem = f"fill_risk_{order.risk_amount:.2f}_over_limit_{limit:.2f}"

    if problem is None and not _ensure_protection(position, is_buy, sl, tp, sym_info):
        problem = "stop_loss_not_applied"

    if problem is None:
        order.status = STATUS_OPENED
        return

    order.reason = problem
    closed = emergency_close(position.ticket, problem)
    order.status = STATUS_EMERGENCY_CLOSED if closed else STATUS_UNPROTECTED


def _ensure_protection(position, is_buy: bool, sl: float, tp: float, sym_info) -> bool:
    """Controlla SL e TP sul broker. False solo se lo SL autorizzato non è in vigore."""
    half_tick = (sym_info.trade_tick_size or sym_info.point) / 2

    def sl_ok(pos) -> bool:
        if pos.sl == 0.0:
            return False
        return pos.sl >= sl - half_tick if is_buy else pos.sl <= sl + half_tick

    def tp_ok(pos) -> bool:
        return not tp or abs(pos.tp - tp) <= half_tick

    for _ in range(config.PROTECTION_ATTEMPTS):
        if sl_ok(position) and tp_ok(position):
            return True
        new_sl = position.sl if sl_ok(position) else sl
        logger.warning(
            "%s ticket=%d: SL/TP diversi dal richiesto (SL %.5f, TP %.5f) — correzione",
            position.symbol, position.ticket, position.sl, position.tp,
        )
        _send_sltp(position, new_sl, tp or position.tp)
        time.sleep(config.ORDER_VERIFY_DELAY_SECONDS)
        current = _get_position_by_ticket(position.ticket)
        if current is not None:
            position = current

    if sl_ok(position):
        if not tp_ok(position):
            logger.error(
                "%s ticket=%d: TP non applicato, SL in vigore", position.symbol, position.ticket
            )
        return True
    return False


def _position_id_from_result(result) -> int:
    """Il deal è la fonte del position_id; result.order è solo il ripiego."""
    if result.deal:
        deals = mt5.history_deals_get(ticket=result.deal)
        if deals:
            return deals[0].position_id
    return result.order


def _wait_for_position(ticket: int):
    for attempt in range(config.ORDER_VERIFY_ATTEMPTS):
        if attempt:
            time.sleep(config.ORDER_VERIFY_DELAY_SECONDS)
        position = _get_position_by_ticket(ticket)
        if position is not None:
            return position
    return None


def _wait_for_new_position(symbol: str, is_buy: bool, known_tickets: set[int]):
    wanted_type = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL
    for attempt in range(config.ORDER_VERIFY_ATTEMPTS):
        if attempt:
            time.sleep(config.ORDER_VERIFY_DELAY_SECONDS)
        for position in fetch_positions() or []:
            if (
                position.ticket not in known_tickets
                and position.symbol == symbol
                and position.type == wanted_type
            ):
                return position
    return None


# ---------------------------------------------------------------------------
# Position management
# ---------------------------------------------------------------------------

def _send_sltp(position, sl: float, tp: float) -> bool:
    sym_info = mt5.symbol_info(position.symbol)
    if sym_info is None:
        logger.error("modify_sl: symbol info non disponibile per %s", position.symbol)
        return False

    request = {
        "action":   mt5.TRADE_ACTION_SLTP,
        "symbol":   position.symbol,
        "position": position.ticket,
        "sl":       normalize_price(sl, sym_info.trade_tick_size, sym_info.digits),
        "tp":       normalize_price(tp, sym_info.trade_tick_size, sym_info.digits) if tp else 0.0,
    }
    result = mt5.order_send(request)

    if result is None or result.retcode not in (
        mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_NO_CHANGES
    ):
        logger.error(
            "modify_sl failed for ticket %s – retcode: %s",
            position.ticket, result.retcode if result else mt5.last_error(),
        )
        return False

    logger.info(
        "SL/TP MODIFIED | Ticket: %s | SL: %.5f | TP: %.5f",
        position.ticket, request["sl"], request["tp"],
    )
    return True


def modify_sl(ticket: int, new_sl: float, symbol: str) -> bool:
    """
    Update the stop-loss of an open position identified by *ticket*.

    Parameters
    ----------
    ticket  : int    MT5 position ticket.
    new_sl  : float  New stop-loss price.
    symbol  : str    Instrument name.

    Returns
    -------
    bool  True on success.
    """
    position = _get_position_by_ticket(ticket)
    if position is None:
        logger.warning("modify_sl: position %s not found.", ticket)
        return False
    return _send_sltp(position, new_sl, position.tp)


def fetch_positions() -> Optional[list]:
    """Posizioni aperte da questo bot, oppure None se MT5 non risponde."""
    positions = mt5.positions_get()
    if positions is None:
        return None
    return [p for p in positions if p.magic == config.MAGIC_NUMBER]


def get_positions(symbol: Optional[str] = None) -> list:
    """
    Return all open positions placed by this bot (filtered by MAGIC_NUMBER).

    Una lista vuota può significare anche che MT5 non ha risposto: chi deve
    dedurne che una posizione è chiusa deve usare fetch_positions().

    Parameters
    ----------
    symbol : str, optional
        If provided, return only positions for that symbol.

    Returns
    -------
    list of MT5 position objects.
    """
    positions = fetch_positions() or []
    if symbol:
        return [p for p in positions if p.symbol == symbol]
    return positions


def close_trade(ticket: int, symbol: str, lot_size: float, order_type: int) -> bool:
    """
    Close an open position at current market price.

    Parameters
    ----------
    ticket     : int   MT5 position ticket.
    symbol     : str   Instrument name.
    lot_size   : float Volume to close (partial close supported).
    order_type : int   MT5 position type constant (ORDER_TYPE_BUY / SELL).

    Returns
    -------
    bool  True on success.
    """
    price_info = get_price(symbol)
    sym_info   = mt5.symbol_info(symbol)
    if price_info is None or sym_info is None:
        return False

    filling = select_filling_mode(sym_info)
    if filling is None:
        logger.error("close_trade: nessuna modalità di riempimento per %s", symbol)
        return False

    # Close direction is opposite to opening direction
    if order_type == mt5.ORDER_TYPE_BUY:
        close_type = mt5.ORDER_TYPE_SELL
        price = price_info["bid"]
    else:
        close_type = mt5.ORDER_TYPE_BUY
        price = price_info["ask"]

    request = {
        "action":      mt5.TRADE_ACTION_DEAL,
        "position":    ticket,
        "symbol":      symbol,
        "volume":      floor_volume(lot_size, sym_info.volume_step),
        "type":        close_type,
        "price":       price,
        "deviation":   config.SLIPPAGE,
        "magic":       config.MAGIC_NUMBER,
        "comment":     f"close_{config.ORDER_COMMENT}",
        "type_time":   mt5.ORDER_TIME_GTC,
        "type_filling": filling,
    }

    result = mt5.order_send(request)

    if result is None or result.retcode not in (
        mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_DONE_PARTIAL
    ):
        logger.error(
            "close_trade failed for ticket %s – retcode: %s",
            ticket, result.retcode if result else mt5.last_error(),
        )
        return False

    logger.info("TRADE CLOSED | Ticket: %s | Symbol: %s | Price: %.5f", ticket, symbol, price)
    return True


def emergency_close(ticket: int, reason: str) -> bool:
    """
    Chiude una posizione che non può restare aperta. True solo quando la
    posizione risulta sparita: una chiusura può riempirsi solo in parte.
    """
    logger.critical("CHIUSURA DI EMERGENZA | ticket=%s | %s", ticket, reason)

    for attempt in range(config.EMERGENCY_CLOSE_ATTEMPTS):
        if attempt:
            time.sleep(config.ORDER_VERIFY_DELAY_SECONDS)
        positions = mt5.positions_get(ticket=ticket)
        if positions is None:
            continue
        if not positions:
            logger.critical("Chiusura di emergenza riuscita | ticket=%s", ticket)
            return True
        position = positions[0]
        close_trade(position.ticket, position.symbol, position.volume, position.type)

    time.sleep(config.ORDER_VERIFY_DELAY_SECONDS)
    positions = mt5.positions_get(ticket=ticket)
    if positions is not None and not positions:
        logger.critical("Chiusura di emergenza riuscita | ticket=%s", ticket)
        return True

    logger.critical(
        "CHIUSURA DI EMERGENZA FALLITA | ticket=%s: intervento manuale necessario", ticket
    )
    return False


# ---------------------------------------------------------------------------
# Closed deals history (for reconciliation)
# ---------------------------------------------------------------------------

def summarize_position(position_id: int) -> Optional[PositionSummary]:
    """
    Aggrega tutti i deal di una posizione, comprese le chiusure parziali.
    Commissioni e swap possono stare anche sul deal di ingresso, quindi
    il PnL netto si calcola sull'intera posizione.

    Restituisce None se la history non contiene ancora l'ingresso: non significa
    che la posizione non esista, e la chiamata va ripetuta più avanti.
    """
    deals = mt5.history_deals_get(position=position_id)
    if not deals:
        return None

    deals   = sorted(deals, key=lambda d: (d.time_msc, d.ticket))
    entries = [d for d in deals if d.entry == mt5.DEAL_ENTRY_IN]
    exits   = [
        d for d in deals
        if d.entry in (mt5.DEAL_ENTRY_OUT, mt5.DEAL_ENTRY_OUT_BY, mt5.DEAL_ENTRY_INOUT)
    ]
    if not entries:
        return None

    entry_volume  = sum(d.volume for d in entries)
    closed_volume = sum(d.volume for d in exits)

    return PositionSummary(
        position_id=position_id,
        symbol=entries[0].symbol,
        entry_volume=entry_volume,
        closed_volume=closed_volume,
        avg_entry_price=sum(d.price * d.volume for d in entries) / entry_volume,
        avg_exit_price=(
            sum(d.price * d.volume for d in exits) / closed_volume if closed_volume > 0 else 0.0
        ),
        gross_profit=sum(d.profit for d in deals),
        commission=sum(d.commission for d in deals),
        swap=sum(d.swap for d in deals),
        fee=sum(d.fee for d in deals),
        open_time=entries[0].time,
        close_time=exits[-1].time if exits else 0,
        close_reason=exits[-1].reason if exits else None,
    )


def estimate_server_offset() -> Optional[int]:
    """
    Scarto in secondi tra l'ora del server e UTC, dedotto dal tick più recente.
    None se i tick non sono abbastanza freschi, ad esempio a mercato chiuso.
    """
    ticks = [mt5.symbol_info_tick(symbol) for symbol in config.SYMBOLS]
    times = [tick.time for tick in ticks if tick is not None]
    if not times:
        return None

    difference = max(times) - time.time()
    offset     = round(difference / 1800) * 1800
    if abs(difference - offset) > 120 or abs(offset) > 14 * 3600:
        return None
    return offset


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _get_position_by_ticket(ticket: int):
    """Return a single MT5 position object by ticket, or None."""
    positions = mt5.positions_get(ticket=ticket)
    return positions[0] if positions else None
