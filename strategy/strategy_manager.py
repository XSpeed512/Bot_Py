"""
strategy/strategy_manager.py
=============================
Strategy Manager — Orchestratore Multi-Strategia

Responsabilità:
  1. Inizializza tutte le strategie abilitate da config.py
  2. Per ogni simbolo, determina il regime di mercato (una volta sola)
  3. Esegue solo le strategie compatibili con il regime corrente
  4. Applica la regola di conflitto direzione (no LONG+SHORT stesso simbolo)
  5. Restituisce lista di TradeSignal validi, ordinati per confidence

Regola conflitto:
  - ALLOW_OPPOSITE_DIRECTION_SAME_SYMBOL = False (default)
  - Se esiste già una posizione LONG su EURUSD, nessuna strategia
    può aprire SHORT su EURUSD — indipendentemente dalla strategia
  - Se esiste già una posizione LONG su EURUSD, un'altra strategia
    può aprire un secondo LONG (se MAX_POSITIONS_PER_SYMBOL lo permette)
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

import pandas as pd

import config
from strategy.base_strategy import TradeSignal
from strategy.regime import RegimeDetector
from utils.logger import get_logger

logger = get_logger(__name__)


class StrategyManager:
    """
    Punto di accesso unico per tutti i segnali del bot.
    Istanziato una volta in main.py.
    """

    def __init__(self, risk_manager, tracker, strategy_blocks: Optional[list[dict]] = None):
        """
        strategy_blocks: blocchi parametri da usare al posto di quelli di config.py.
        Il walk-forward li usa per provare varianti senza toccare la configurazione live.
        """
        self._risk_manager    = risk_manager
        self._tracker         = tracker
        self._strategy_blocks = (
            list(strategy_blocks) if strategy_blocks is not None else config.get_all_strategies()
        )
        self._regime_detector = RegimeDetector(
            config.build_strategy_config(config.STRAT_TREND)
        )
        self._strategies      = self._init_strategies()

        logger.info(
            "StrategyManager inizializzato con %d strategie: %s",
            len(self._strategies),
            [s.name for s in self._strategies],
        )

    # ─── Inizializzazione strategie ───────────────────────────────

    # ─── Registry dinamico ────────────────────────────────────────
    # Per aggiungere una nuova strategia senza toccare questo file:
    #   1. Crea strategy/my_strategy.py ereditando BaseStrategy
    #   2. Aggiungi il blocco STRAT_MY in config.py (con "name": "my_strategy")
    #   3. Registra il modulo qui sotto in STRATEGY_REGISTRY
    STRATEGY_REGISTRY: dict[str, str] = {
        "trend_following": "strategy.trend_following.TrendFollowingStrategy",
        "pullback_trend":  "strategy.pullback_trend.PullbackTrendStrategy",
        "mean_reversion":  "strategy.mean_reversion.MeanReversionStrategy",
        "breakout":        "strategy.breakout.BreakoutStrategy",
        # Aggiungi nuove strategie qui:
        # "my_strategy": "strategy.my_strategy.MyStrategy",
    }

    def _init_strategies(self) -> list:
        """
        Istanzia dinamicamente le strategie abilitate in config.py.
        Usa STRATEGY_REGISTRY per risolvere classe → modulo senza import fissi.
        """
        instances = [self._build_strategy(block) for block in self._strategy_blocks]
        return [instance for instance in instances if instance is not None]

    def _build_strategy(self, strat_cfg: dict):
        import importlib

        name       = strat_cfg["name"]
        class_path = self.STRATEGY_REGISTRY.get(name)

        if class_path is None:
            logger.warning(
                "Strategia '%s' non registrata in STRATEGY_REGISTRY — skip. "
                "Aggiungila nel registry di StrategyManager per abilitarla.",
                name,
            )
            return None

        try:
            module_path, class_name = class_path.rsplit(".", 1)
            module = importlib.import_module(module_path)
            cls    = getattr(module, class_name)
        except (ImportError, AttributeError) as e:
            logger.error("Impossibile caricare la strategia '%s' (%s): %s", name, class_path, e)
            return None

        adv_cfg = config.build_strategy_config(strat_cfg)
        logger.info("Strategia caricata: %s (regimi: %s)", name, strat_cfg.get("regimes", []))
        return cls(adv_cfg, self._risk_manager, self._tracker)

    # ─── API pubblica ─────────────────────────────────────────────

    def get_signals(
        self,
        symbol:           str,
        df_ltf:           pd.DataFrame,
        df_htf:           pd.DataFrame,
        spread_pct:       float,
        open_positions:   list[dict],   # Posizioni aperte attuali (da MT5)
        total_open_count: int,
        current_time:     Optional[datetime] = None,
    ) -> list[TradeSignal]:
        """
        Analizza il simbolo con tutte le strategie compatibili e
        restituisce i segnali validi ordinati per confidence.

        Parameters
        ----------
        symbol           : Es. "EURUSD"
        df_ltf           : OHLCV LTF
        df_htf           : OHLCV HTF
        spread_pct       : Spread corrente %
        open_positions   : Lista dict posizioni aperte (da market_data)
        total_open_count : Totale posizioni aperte su tutti i simboli
        current_time     : Ora UTC della decisione; il backtest passa quella simulata
        """
        if len(df_ltf) < 60 or len(df_htf) < 20:
            logger.debug("%s: dati insufficienti — skip", symbol)
            return []

        # ── 1. Regime di mercato (calcolato una volta per simbolo) ─
        regime_result = self._regime_detector.detect(df_htf)
        regime_name   = regime_result.regime.value
        logger.info(
            "%s | Regime: %s | ADX=%.1f BBW=%.4f ATR_ratio=%.2f conf=%.0f%%",
            symbol, regime_name, regime_result.adx, regime_result.bbw,
            regime_result.atr_ratio, regime_result.confidence * 100,
        )

        # ── 2. Posizioni esistenti su questo simbolo ──────────────
        symbol_positions = [p for p in open_positions if p.get("symbol") == symbol]
        existing_directions = {p.get("type", "").lower() for p in symbol_positions}
        existing_strategies = {p.get("strategy", "") for p in symbol_positions}

        # ── 3. Controlla limiti posizioni per simbolo ─────────────
        if len(symbol_positions) >= config.max_positions_for(symbol):
            logger.debug("%s: max posizioni per simbolo raggiunto (%d)",
                         symbol, config.max_positions_for(symbol))
            return []

        if current_time is None:
            current_time = datetime.now(tz=timezone.utc)
        signals = []

        # ── 4. Esegui ogni strategia compatibile con il regime ────
        for strategy in self._strategies:

            # Salta se il regime non è compatibile
            if not strategy.is_regime_allowed(regime_name):
                logger.debug("%s [%s]: regime %s non consentito — skip",
                             symbol, strategy.name, regime_name)
                continue

            # Salta se questa strategia ha già una posizione aperta su questo simbolo
            if strategy.name in existing_strategies:
                logger.debug("%s [%s]: già in posizione — skip", symbol, strategy.name)
                continue

            # Genera il segnale
            try:
                signal = strategy.check_entry_signal(
                    symbol=symbol,
                    df_ltf=df_ltf,
                    df_htf=df_htf,
                    regime_name=regime_name,
                    open_positions_count=total_open_count,
                    current_time=current_time,
                    spread_pct=spread_pct,
                )
            except Exception as e:
                logger.exception("[%s] %s: errore in check_entry_signal: %s",
                                 strategy.name, symbol, e)
                continue

            if signal is None:
                continue

            # ── 5. Controllo conflitto direzione ──────────────────
            if not config.ALLOW_OPPOSITE_DIRECTION_SAME_SYMBOL:
                signal_dir = signal.direction.lower()
                # "buy" e "long" sono equivalenti, "sell" e "short" pure
                sig_is_long   = signal_dir in ("buy", "long")
                has_long_open  = any(d in ("buy", "long")  for d in existing_directions)
                has_short_open = any(d in ("sell", "short") for d in existing_directions)

                if sig_is_long and has_short_open:
                    logger.info(
                        "%s [%s]: segnale LONG bloccato — posizione SHORT già aperta (conflitto)",
                        symbol, strategy.name
                    )
                    continue
                if not sig_is_long and has_long_open:
                    logger.info(
                        "%s [%s]: segnale SHORT bloccato — posizione LONG già aperta (conflitto)",
                        symbol, strategy.name
                    )
                    continue

            signals.append(signal)
            # Aggiorna le direzioni per i check successivi (stessa iterazione)
            existing_directions.add(signal.direction.lower())
            existing_strategies.add(strategy.name)

        # Ordina per confidence decrescente
        signals.sort(key=lambda s: s.confidence, reverse=True)

        if signals:
            logger.info(
                "%s: %d segnale/i generato/i → %s",
                symbol,
                len(signals),
                [(s.strategy_name, s.direction, f"conf={s.confidence}") for s in signals],
            )

        return signals

    # ─── Parametri adattati ───────────────────────────────────────

    def apply_block(self, strategy_name: str, block: dict) -> None:
        """
        Sostituisce i parametri di una strategia ricreandola: scoring e filtri leggono
        la configurazione alla creazione. config.py non viene toccato.
        """
        instance = self._build_strategy(block)
        if instance is None:
            raise ValueError(f"Strategia '{strategy_name}' non costruibile")
        self._strategies = [instance if s.name == strategy_name else s for s in self._strategies]
        self._strategy_blocks = [
            block if b["name"] == strategy_name else b for b in self._strategy_blocks
        ]
        logger.info("Parametri aggiornati per la strategia: %s", strategy_name)

    def get_strategy_blocks(self) -> list[dict]:
        return list(self._strategy_blocks)

    def get_strategy_names(self) -> list[str]:
        return [s.name for s in self._strategies]
    def register_strategy(self, name: str, class_path: str) -> None:
        """
        Registra una nuova strategia a runtime senza riavviare il bot.
        Utile per testing o per aggiungere strategie dinamicamente.

        Parameters
        ----------
        name       : Identificatore univoco (deve corrispondere al "name" in config)
        class_path : Percorso puntato, es. "strategy.my_strategy.MyStrategy"

        Esempio:
            manager.register_strategy(
                "scalping", "strategy.scalping.ScalpingStrategy"
            )
        """
        import importlib
        self.STRATEGY_REGISTRY[name] = class_path

        # Cerca il cfg in config
        strat_cfg = next(
            (s for s in config.get_all_strategies() if s["name"] == name),
            None,
        )
        if strat_cfg is None:
            logger.warning(
                "register_strategy: '%s' registrato nel registry ma nessun blocco "
                "config trovato. Aggiungilo in config.py per abilitarlo.",
                name,
            )
            return

        try:
            module_path, class_name = class_path.rsplit(".", 1)
            module = importlib.import_module(module_path)
            cls    = getattr(module, class_name)
            adv_cfg = config.build_strategy_config(strat_cfg)
            instance = cls(adv_cfg, self._risk_manager, self._tracker)
            self._strategies.append(instance)
            logger.info("Strategia '%s' aggiunta a runtime con successo.", name)
        except Exception as e:
            logger.error("Impossibile aggiungere la strategia '%s' a runtime: %s", name, e)
