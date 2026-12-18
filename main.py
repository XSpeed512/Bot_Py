"""
main.py
=======
Bot Loop Principale — Versione Multi-Strategia

Cambiamenti rispetto alla versione precedente:
  - EntryStrategy sostituita da StrategyManager (orchestratore multi-strategia)
  - record_trade_open ora salva anche il campo 'strategy'
  - open_positions passato come lista di dict con campo 'strategy' per il conflitto-direzione
  - le modifiche ai parametri passano da self_improve/adaptation.py
  - Tutti i BUG FIX precedenti mantenuti

Stato delle posizioni: MT5 e il DB sono le uniche fonti. Le chiusure passano tutte
da execution/reconciliation.py, sia all'avvio sia durante il loop.
"""

from __future__ import annotations

import argparse
import sys
import time
import signal
from datetime import datetime, timezone
from typing import Optional

import MetaTrader5 as mt5
import pandas as pd

import config
from utils.logger import get_logger
from utils.server_time import server_to_utc
from data.market_data import MarketData
from execution.broker_connector import (
    open_trade, get_positions,
    STATUS_EMERGENCY_CLOSED, STATUS_OPENED, STATUS_REJECTED, STATUS_UNPROTECTED, STATUS_UNVERIFIED,
)
from execution.reconciliation import reconcile_trades
from risk.risk_manager import RiskManager
from risk.position_manager import manage_positions
from strategy.strategy_manager import StrategyManager
from ai.learning_module import LearningModule
from news.news_filter import NewsEvent
from ops import runtime
from self_improve.adaptation import AdaptationManager
from self_improve.tracker import PerformanceTracker
from utils.alerts import flush_alerts, send_alert

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Shutdown graceful
# ---------------------------------------------------------------------------

_running = True

def _on_shutdown(sig, frame):
    global _running
    logger.info("Segnale di shutdown ricevuto. Chiusura bot in corso...")
    _running = False

signal.signal(signal.SIGINT,  _on_shutdown)
signal.signal(signal.SIGTERM, _on_shutdown)
if hasattr(signal, "SIGBREAK"):
    signal.signal(signal.SIGBREAK, _on_shutdown)


# ---------------------------------------------------------------------------
# Loop principale
# ---------------------------------------------------------------------------

def run(paper_mode: bool = False) -> None:
    logger.info("=" * 60)
    logger.info(
        "AdaptiveBot avviato | paper=%s | simboli=%s | strategie=%s",
        paper_mode, config.SYMBOLS,
        [s["name"] for s in config.get_all_strategies()],
    )
    logger.info("=" * 60)

    # ── Inizializzazione moduli ──────────────────────────────────
    market_data = MarketData()
    if not market_data.connect():
        logger.critical("Impossibile connettersi a MT5. Uscita.")
        send_alert("mt5_connect", "Bot: impossibile connettersi a MT5 all'avvio.")
        sys.exit(1)

    # Il tipo di conto decide quali statistiche si leggono e dove si scrivono
    dataset = _account_dataset()
    logger.info("MT5 connesso. Dataset: %s. Avvio loop trading.", dataset)

    risk_manager = RiskManager(state_path=config.RISK_STATE_FILE)
    learning_mod = LearningModule(dataset)
    news_filter  = NewsEvent()

    adv_cfg = config.build_strategy_config(config.STRAT_TREND)
    tracker = PerformanceTracker(adv_cfg, dataset=dataset)

    adaptation = AdaptationManager(tracker, dataset)

    # StrategyManager sostituisce EntryStrategy
    strategy_manager = StrategyManager(risk_manager, tracker, adaptation.effective_blocks())
    adaptation.bind(strategy_manager)

    # ── Riconciliazione all'avvio ────────────────────────────────
    logger.info("Verifica trade chiusi mentre il bot era offline...")
    _sync_risk_state(market_data, risk_manager)
    recon_report = reconcile_trades(
        learning_mod, tracker, risk_manager, risk_manager.account.balance
    )
    logger.info(
        "Riconciliazione: %d chiusi | %d ancora aperti | %d in attesa di history | %d adottati",
        recon_report["reconciled"],
        recon_report["still_open"],
        recon_report["pending"],
        recon_report["adopted"],
    )

    send_alert(
        "bot_started",
        f"Bot avviato | dataset {dataset} | paper {paper_mode} | "
        f"balance {risk_manager.account.balance:.2f}",
    )
    connection = runtime.ConnectionWatch()

    # ── Loop principale — 1 iterazione/secondo ───────────────────
    # I segnali vengono generati solo su nuova candle H1 chiusa.
    # La gestione posizioni (SL/TP/trailing) gira ogni secondo.
    _loop_iter: int = 0
    while _running:
        try:
            loop_start  = time.time()
            now         = datetime.now(tz=timezone.utc)
            _loop_iter += 1
            # Separatore log solo ogni ~60 iterazioni (≈1 minuto)
            if _loop_iter % 60 == 1:
                logger.info("─" * 50 + " [iter %d]", _loop_iter)

            if runtime.stop_requested():
                logger.info("Arresto richiesto")
                break

            # 1-2. Balance, equity e limiti di perdita, a ogni ciclo.
            #      Il blocco ferma solo le nuove entrate: i passi 3 e 4 girano sempre.
            block_reason = _sync_risk_state(market_data, risk_manager)
            connected = _watch_connection(market_data, connection)
            if not connected:
                block_reason = block_reason or "terminal_disconnected"

            if _loop_iter % 10 == 1:
                runtime.write_heartbeat(
                    iteration=_loop_iter,
                    paper=paper_mode,
                    connected=connected,
                    block_reason=block_reason,
                    balance=risk_manager.account.balance,
                    equity=risk_manager.account.equity,
                )

            # 3. Trailing stop / break-even
            atr_map = _build_atr_map(market_data)
            manage_positions(
                atr_map,
                trade_lookup=learning_mod.get_open_trade_by_ticket,
            )

            # 4. Allinea il DB a MT5 (ogni 10s è sufficiente)
            if _loop_iter % 10 == 0:
                reconcile_trades(
                    learning_mod, tracker, risk_manager, risk_manager.account.balance
                )

            # Anche con le entrate bloccate: un rollback non deve aspettare
            if _loop_iter % 60 == 0:
                adaptation.tick(risk_manager.account.balance)

            if block_reason:
                _sleep_to_next_second(loop_start)
                continue

            # 5. Posizioni aperte attuali
            open_positions_mt5 = get_positions()
            open_count         = len(open_positions_mt5)

            # Converti in lista dict arricchita con il campo 'strategy'
            open_positions_dict = _enrich_positions_with_strategy(
                open_positions_mt5, learning_mod
            )
            # Una sola posizione per coppia (simbolo, strategia)
            active_keys = {(p["symbol"], p["strategy"]) for p in open_positions_dict}

            if open_count >= config.MAX_OPEN_TRADES:
                logger.debug("Max posizioni aperte (%d) — skip nuove entry", open_count)
                _sleep_to_next_second(loop_start)
                continue

            # 6. Scansiona simboli con StrategyManager
            #    I segnali vengono generati SOLO su nuova candle H1 chiusa.
            #    La gestione posizioni (step 3) gira invece ogni secondo.
            for symbol in config.SYMBOLS:

                # News filter
                if news_filter.is_news_time(symbol, now):
                    logger.info("%s: news imminenti — skip", symbol)
                    continue

                # Dati OHLCV — scaricati ogni iterazione per il position monitor,
                # ma la logica di entry viene eseguita solo su candle nuova.
                df_htf = market_data.get_ohlcv_htf(symbol)
                df_ltf = market_data.get_ohlcv_ltf(symbol)
                decision_time = _decision_time(df_ltf)
                # MT5 includes the still-forming bar at position 0; strategies
                # must receive only bars that are already closed.
                if df_htf is not None:
                    df_htf = df_htf.iloc[:-1]
                if df_ltf is not None:
                    df_ltf = df_ltf.iloc[:-1]

                # ── Check nuova candle chiusa ──────────────────────────────────
                # Se la candle H1 non è nuova, saltiamo la generazione segnali
                # (la gestione posizioni è già stata fatta al passo 3 sopra)
                if not _new_candle_closed(symbol, df_ltf):
                    logger.debug("%s: nessuna nuova candle H1 — skip segnali", symbol)
                    continue
                if df_htf is None or df_ltf is None:
                    continue

                spread = market_data.get_spread_pct(symbol)
                if spread is None:
                    logger.warning("%s: spread non affidabile — nessuna nuova entrata", symbol)
                    continue

                # StrategyManager restituisce lista di segnali (uno per strategia)
                signals = strategy_manager.get_signals(
                    symbol=symbol,
                    df_ltf=df_ltf,
                    df_htf=df_htf,
                    spread_pct=spread,
                    open_positions=open_positions_dict,
                    total_open_count=open_count,
                    current_time=decision_time,
                )

                symbol_open_count = sum(
                    1 for p in open_positions_dict if p["symbol"] == symbol
                )

                for signal in signals:
                    key = (symbol, signal.strategy_name)

                    # Salta se questa (symbol, strategia) ha già una posizione aperta
                    if key in active_keys:
                        logger.debug(
                            "%s [%s]: segnale già attivo — skip",
                            symbol, signal.strategy_name
                        )
                        continue

                    # Paper mode
                    if paper_mode:
                        logger.info(
                            "[PAPER] %s %s [%s] | entry=%.5f SL=%.5f TP=%.5f | "
                            "%.2f lotti | conf=%.1f | regime=%s",
                            symbol, signal.direction.upper(), signal.strategy_name,
                            signal.entry_price, signal.stop_loss, signal.take_profit,
                            signal.volume, signal.confidence, signal.regime,
                        )
                        continue

                    # I segnali di un ciclo sono stati valutati sullo stesso conteggio:
                    # i limiti vanno riverificati ordine per ordine.
                    if open_count >= config.MAX_OPEN_TRADES:
                        logger.info("%s [%s]: max posizioni raggiunto — segnale scartato",
                                    symbol, signal.strategy_name)
                        continue
                    if symbol_open_count >= config.max_positions_for(symbol):
                        logger.info("%s [%s]: max posizioni per simbolo — segnale scartato",
                                    symbol, signal.strategy_name)
                        continue

                    # Ultimo controllo del rischio sul prezzo eseguibile
                    execution = risk_manager.check_execution(
                        symbol=symbol,
                        direction=signal.direction,
                        volume=signal.volume,
                        stop_loss=signal.stop_loss,
                        budget=signal.risk_budget,
                    )
                    if not execution.approved:
                        logger.warning(
                            "%s [%s]: ordine rifiutato prima dell'invio — %s",
                            symbol, signal.strategy_name, execution.rejection_reason,
                        )
                        continue
                    signal.volume      = execution.volume
                    signal.risk_amount = execution.risk_amount

                    # Esegui ordine
                    order = open_trade(
                        symbol=symbol,
                        order_type=signal.direction,
                        volume=signal.volume,
                        sl=signal.stop_loss,
                        tp=signal.take_profit,
                        max_risk=signal.risk_budget,
                    )

                    # Con un ticket la posizione va registrata anche se è stata
                    # richiusa d'emergenza: costi e risultato sono reali.
                    if order.ticket:
                        logger.info(
                            "%s %s [%s] ticket=%d stato=%s%s",
                            symbol, signal.direction.upper(),
                            signal.strategy_name, order.ticket, order.status,
                            f" motivo={order.reason}" if order.reason else "",
                        )
                        signal.ticket = order.ticket
                        _notify_order(order, symbol, signal.direction, signal.strategy_name)
                        active_keys.add(key)
                        if order.status != STATUS_EMERGENCY_CLOSED:
                            open_count += 1
                            symbol_open_count += 1

                        learning_mod.record_trade_open(
                            symbol=symbol,
                            direction=signal.direction,
                            entry_price=order.fill_price or order.requested_price,
                            sl=signal.stop_loss,
                            tp=signal.take_profit,
                            volume=order.filled_volume or order.requested_volume,
                            signal_entry=signal.entry_price,
                            requested_volume=order.requested_volume,
                            entry_spread=order.spread,
                            confidence=signal.confidence,
                            trade_quality=signal.trade_quality,
                            risk_score=signal.risk_score,
                            regime=signal.regime,
                            ticket=order.ticket,
                            trend_score=signal.trend_score,
                            momentum_score=signal.momentum_score,
                            volume_score=signal.volume_score,
                            structure_score=signal.structure_score,
                            volatility_score=signal.volatility_score,
                            strategy=signal.strategy_name,
                            risk_budget=signal.risk_budget,
                            risk_amount=(
                                order.risk_amount
                                if order.risk_amount is not None
                                else signal.risk_amount
                            ),
                        )
                    else:
                        _notify_order_without_ticket(order, symbol, signal.strategy_name)

            _sleep_to_next_second(loop_start)

        except KeyboardInterrupt:
            break
        except Exception as e:
            logger.exception("Errore non gestito nel loop principale: %s", e)
            send_alert("loop_error", f"Errore nel loop del bot: {type(e).__name__}: {e}")
            time.sleep(30)

    market_data.disconnect()
    logger.info("Bot fermato.")
    send_alert("bot_stopped", "Bot fermato in modo ordinato.")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_last_block_reason: Optional[str] = None
_UNAVAILABLE_REASONS = {"account_unavailable", "positions_unavailable"}


def _account_dataset() -> str:
    """Conto demo o reale. Se non si sa, il bot non parte: mescolerebbe i risultati."""
    account = mt5.account_info()
    if account is None:
        logger.critical("Tipo di conto non disponibile: %s. Uscita.", mt5.last_error())
        sys.exit(1)
    return "demo" if account.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO else "live"


def _sync_risk_state(market_data: MarketData, risk_manager: RiskManager) -> Optional[str]:
    """
    Sincronizza il conto e restituisce il motivo del blocco delle nuove entrate, o None.
    Dati assenti bloccano solo il ciclo corrente, senza far scattare i limiti:
    un conto non leggibile non equivale a un conto azzerato.
    """
    global _last_block_reason

    snapshot = market_data.get_account_snapshot()
    if snapshot is None:
        reason = "account_unavailable"
    elif mt5.positions_get() is None:
        reason = "positions_unavailable"
    else:
        risk_manager.update_account(
            snapshot["balance"], equity=snapshot["equity"], login=snapshot["login"]
        )
        reason = risk_manager.entry_block_reason()

    # Il kill switch manuale vale sopra ogni altro motivo; le posizioni aperte restano gestite
    if runtime.kill_switch_active():
        reason = "manual_kill_switch"

    if reason != _last_block_reason:
        if reason:
            logger.warning("Nuove entrate bloccate: %s", reason)
        else:
            logger.info("Nuove entrate riabilitate")
        # Dati assenti: ne parla _watch_connection, se l'assenza dura
        if reason not in _UNAVAILABLE_REASONS:
            send_alert(
                f"block_{reason}",
                f"Nuove entrate bloccate: {reason}" if reason else "Nuove entrate riabilitate",
            )
        _last_block_reason = reason
    return reason


def _watch_connection(market_data: MarketData, watch: runtime.ConnectionWatch) -> bool:
    """Controlla il terminale, avvisa se resta scollegato e riprova a collegarsi."""
    connected = market_data.is_connected()
    event = watch.update(connected)
    if event == "lost":
        logger.error("Terminale MT5 scollegato: nuove entrate bloccate, stop e TP restano sul broker")
        send_alert(
            "connection",
            "Terminale MT5 scollegato: nuove entrate bloccate e trailing fermo. "
            "Stop e take profit restano sul broker.",
        )
    elif event == "restored":
        logger.info("Terminale MT5 di nuovo collegato")
        send_alert("connection_restored", "Terminale MT5 di nuovo collegato.")
    if not connected and watch.retry_due():
        logger.info("Tentativo di riconnessione a MT5")
        market_data.connect()
    return connected


def _build_atr_map(market_data: MarketData) -> dict[str, float]:
    """
    Calcola ATR per ogni simbolo usando i parametri di STRAT_TREND, su barre chiuse.
    L'ATR è usato solo per il trailing stop/break-even in position_manager,
    dove la differenza tra periodi ATR delle strategie è trascurabile.
    """
    atr_map = {}
    for symbol in config.SYMBOLS:
        indicators = market_data.get_indicators(symbol, strat_params=config.STRAT_TREND)
        if indicators:
            atr_map[symbol] = indicators["atr"]
    return atr_map


def _enrich_positions_with_strategy(
    positions: list,
    learning_mod: LearningModule,
) -> list[dict]:
    """
    Converte le posizioni MT5 in dict e aggiunge il campo 'strategy'
    leggendolo dal DB. Serve al StrategyManager per il controllo conflitti.
    """
    result = []
    for p in positions:
        trade_db = learning_mod.get_open_trade_by_ticket(p.ticket)
        strategy = trade_db.get("strategy", "unknown") if trade_db else "unknown"
        result.append({
            "ticket":   p.ticket,
            "symbol":   p.symbol,
            "type":     "long" if p.type == mt5.ORDER_TYPE_BUY else "short",
            "volume":   p.volume,
            "strategy": strategy,
        })
    return result


# ── Candle tracker — cuore del loop accelerato ────────────────────────────
# Tiene traccia dell'ultimo timestamp H1 visto.
# Il loop gira ogni 1 secondo, ma i segnali vengono generati SOLO quando
# una nuova candela H1 si è chiusa — esattamente come prima, ma:
#   • Posizioni aperte (SL/TP/trailing) vengono aggiornate ogni 1s
#   • La candle chiusa viene riconosciuta nei primi secondi, non dopo 60s
_last_candle_ts: dict[str, datetime] = {}  # symbol -> ultimo H1 timestamp visto


def _order_notification(order, symbol: str, direction: str, strategy: str) -> tuple[str, str, bool]:
    """
    Chiave, testo e gravità dell'avviso per un ordine con ticket. Solo una posizione
    verificata e protetta conta come apertura normale: ogni altro stato, anche
    sconosciuto, chiede un controllo.
    """
    ticket = order.ticket
    volume = order.filled_volume or order.requested_volume
    what   = f"{symbol} {direction.upper()} [{strategy}] {volume} lotti, ticket {ticket}"
    reason = f": {order.reason}" if order.reason else ""
    if order.status == STATUS_OPENED:
        return f"opened_{ticket}", f"Aperto {what}", False
    if order.status == STATUS_EMERGENCY_CLOSED:
        return (
            f"emergency_{ticket}",
            f"ATTENZIONE: posizione {what} richiusa d'emergenza{reason}",
            True,
        )
    if order.status == STATUS_UNPROTECTED:
        return (
            f"unprotected_{ticket}",
            f"CRITICO: posizione {what} probabilmente ancora aperta SENZA protezione adeguata: "
            f"chiusura d'emergenza fallita{reason}. Controllare subito su MT5.",
            True,
        )
    if order.status == STATUS_UNVERIFIED:
        return (
            f"unverified_{ticket}",
            f"Esecuzione non ancora verificata: {what}{reason}. "
            f"Posizione non visibile su MT5, la riconciliazione la ricontrollerà.",
            True,
        )
    return (
        f"order_status_{ticket}",
        f"Stato ordine sconosciuto '{order.status}' per {what}{reason}. Controllare su MT5.",
        True,
    )


def _notify_order_without_ticket(order, symbol: str, strategy: str) -> None:
    """
    Senza ticket non c'è nulla da registrare. Solo un rifiuto è sicuramente
    "non aperto": ogni altro stato può nascondere una posizione sul broker.
    """
    try:
        if order.status == STATUS_REJECTED:
            logger.error("Ordine non aperto | %s [%s] — %s", symbol, strategy, order.reason)
            send_alert(f"order_failed_{symbol}", f"Ordine non aperto su {symbol} [{strategy}]: {order.reason}")
            return
        text = (
            f"CRITICO: ordine su {symbol} [{strategy}] con stato '{order.status}' ma senza ticket"
            f"{': ' + order.reason if order.reason else ''}. Una posizione potrebbe esistere su MT5: "
            f"controllare il terminale; la riconciliazione adotta le posizioni del bot non registrate."
        )
        logger.critical(text)
        send_alert(f"order_no_ticket_{symbol}", text)
    except Exception:
        logger.exception("Avviso per l'ordine su %s non inviato", symbol)


def _notify_order(order, symbol: str, direction: str, strategy: str) -> None:
    """Un errore nell'avviso non deve impedire di registrare la posizione."""
    try:
        key, text, critical = _order_notification(order, symbol, direction, strategy)
        if critical:
            logger.critical(text)
        send_alert(key, text)
    except Exception:
        logger.exception("Avviso per il ticket %s non inviato", getattr(order, "ticket", "?"))


def _decision_time(df_ltf: Optional["pd.DataFrame"]) -> Optional[datetime]:
    """
    Ora UTC della decisione: l'apertura della candela in formazione, cioè la
    chiusura dell'ultima candela chiusa. È l'ora che usa anche il backtest.
    L'orologio del PC può essere qualche secondo avanti o indietro: a cavallo
    dell'inizio di una sessione farebbe scartare segnali validi.
    Senza dati restituisce None e la strategia usa l'ora del PC.
    """
    if df_ltf is None or len(df_ltf) == 0 or "timestamp" not in df_ltf.columns:
        return None
    forming = pd.Timestamp(df_ltf["timestamp"].iloc[-1])
    if pd.isna(forming):
        return None
    if forming.tzinfo is not None:
        forming = forming.tz_convert("UTC").tz_localize(None)
    # Le barre MT5 sono in ora del server con la forma di un timestamp Unix
    server_seconds = int((forming - pd.Timestamp("1970-01-01")).total_seconds())
    return server_to_utc(server_seconds)


def _new_candle_closed(symbol: str, df_ltf: "pd.DataFrame") -> bool:
    """
    Restituisce True se da quando abbiamo visto l'ultimo bar H1 per questo
    simbolo ne è apparso uno nuovo — cioè una candela si è appena chiusa.
    """
    global _last_candle_ts
    if df_ltf is None or len(df_ltf) == 0:
        return False
    raw_timestamp = (
        df_ltf["timestamp"].iloc[-1]
        if "timestamp" in df_ltf.columns
        else df_ltf.index[-1]
    )
    last_ts = pd.Timestamp(raw_timestamp)
    if pd.isna(last_ts):
        return False
    if last_ts.tzinfo is None:
        last_ts = last_ts.tz_localize("UTC")
    else:
        last_ts = last_ts.tz_convert("UTC")

    prev_ts = _last_candle_ts.get(symbol)
    if prev_ts is None or last_ts > prev_ts:
        _last_candle_ts[symbol] = last_ts
        return prev_ts is not None  # al primo avvio non generiamo segnali
    return False


def _sleep_to_next_second(loop_start: float) -> None:
    """
    Sleep preciso a 1 secondo invece di LOOP_INTERVAL_SECONDS (60s).
    Il check dei segnali avviene solo su nuova candle H1 — vedi _new_candle_closed().
    """
    elapsed = time.time() - loop_start
    sleep   = max(0.0, 1.0 - elapsed)
    if sleep > 0:
        time.sleep(sleep)


def _sleep_to_next_candle(loop_start: float) -> None:
    """Alias legacy mantenuto per compatibilità con chiamate esistenti."""
    _sleep_to_next_second(loop_start)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="AdaptiveBot Multi-Strategia")
    parser.add_argument("--paper", action="store_true",
                        help="Paper mode: logga segnali senza aprire ordini reali")
    parser.add_argument("--reset-risk-halt", action="store_true",
                        help="Azzera il blocco drawdown o da stato illeggibile ed esce")
    parser.add_argument("--kill-switch", choices=["on", "off"],
                        help="Blocca o riabilita le nuove entrate, anche a bot acceso, ed esce")
    parser.add_argument("--status", action="store_true",
                        help="Mostra lo stato del bot ed esce")
    args = parser.parse_args()
    if args.reset_risk_halt:
        RiskManager(state_path=config.RISK_STATE_FILE).reset_halt()
        return
    if args.kill_switch:
        runtime.set_kill_switch(args.kill_switch == "on")
        print(f"Kill switch: {args.kill_switch}")
        return
    if args.status:
        print(runtime.status_text())
        return

    # Due bot sullo stesso conto aprirebbero ordini doppi
    lock = runtime.SingleInstance(config.BOT_LOCK_FILE)
    if not lock.acquire():
        logger.critical("Un altro bot è già attivo su questo PC. Uscita.")
        sys.exit(runtime.EXIT_ALREADY_RUNNING)

    runtime.clear_stop()
    try:
        run(paper_mode=args.paper)
    except Exception as exc:
        logger.exception("Il bot si è fermato per un errore: %s", exc)
        send_alert("bot_crash", f"Il bot si è fermato per un errore: {type(exc).__name__}: {exc}")
        raise
    finally:
        flush_alerts()
        lock.release()


if __name__ == "__main__":
    main()