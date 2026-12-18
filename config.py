"""
config.py
=========
Configurazione centralizzata — versione multi-strategia.

Ogni strategia ha il proprio blocco di parametri completamente indipendente.
Il LearningModule e il PerformanceTracker ottimizzano ogni strategia
separatamente senza interferire con le altre.
"""

import MetaTrader5 as mt5

# ---------------------------------------------------------------------------
# BROKER / ACCOUNT
# ---------------------------------------------------------------------------
# Le credenziali stanno in config_local.py, escluso da git (modello: config_local.example.py).
# Senza quel file il bot usa la sessione già aperta nel terminale MT5.
try:
    from config_local import MT5_LOGIN, MT5_PASSWORD, MT5_SERVER
except ImportError:
    MT5_LOGIN    = 0
    MT5_PASSWORD = ""
    MT5_SERVER   = ""

# ---------------------------------------------------------------------------
# SIMBOLI E TIMEFRAME
# ---------------------------------------------------------------------------
SYMBOLS = ["EURUSD", "GBPUSD", "XAUUSD", "XUSTEC", "XUS500", "XUS30"]
 
TIMEFRAME     = mt5.TIMEFRAME_H1
TIMEFRAME_HTF = mt5.TIMEFRAME_H4
 
CANDLES_LOOKBACK     = 300
CANDLES_LOOKBACK_HTF = 250
 
# ---------------------------------------------------------------------------
# RISK GLOBALE (limiti di conto, non per-strategia)
# ---------------------------------------------------------------------------
MAX_OPEN_TRADES          = 4      # Totale posizioni aperte contemporaneamente
MAX_POSITIONS_PER_SYMBOL = 2      # Max posizioni sullo stesso simbolo (strategie diverse)
# Eccezioni per simbolo: l'oro si muove molto, quindi un solo trade alla volta
MAX_POSITIONS_BY_SYMBOL  = {"XAUUSD": 1}
RISK_PER_TRADE_PCT       = 1.0    # % balance per singolo trade
# Sotto questo capitale (min tra balance ed equity) il fattore Kelly delle strategie non si applica:
# il budget è capitale × RISK_PER_TRADE_PCT × confidence. Da questa cifra in su Kelly torna attivo.
KELLY_MIN_CAPITAL        = 1000.0
DAILY_LOSS_LIMIT_PCT     = 3.0
WEEKLY_LOSS_LIMIT_PCT    = 5.0
 
MAGIC_NUMBER  = 20240101
SLIPPAGE      = 10
ORDER_COMMENT = "AdaptiveBot_v3"
 
# ---------------------------------------------------------------------------
# REGOLE CONFLITTO DIREZIONE (applicato da StrategyManager)
# Strategie con direzione opposta sullo stesso simbolo NON sono permesse.
# Strategie con stessa direzione sullo stesso simbolo SONO permesse.
# ---------------------------------------------------------------------------
ALLOW_OPPOSITE_DIRECTION_SAME_SYMBOL = False
 
# ---------------------------------------------------------------------------
# REGIME DETECTOR — parametri condivisi
# ---------------------------------------------------------------------------
REGIME_ADX_TRENDING_THRESHOLD  = 25
REGIME_ADX_STRONG_THRESHOLD    = 40
REGIME_BBW_TRENDING_RATIO      = 1.0    # In trend solo con bande più larghe della propria mediana
REGIME_ATR_HIGH_VOL_MULTIPLIER = 1.5
REGIME_ATR_LOW_VOL_MULTIPLIER  = 0.5
REGIME_LOOKBACK                = 100
 
# ---------------------------------------------------------------------------
# STRATEGIA 1 — TREND FOLLOWING (strategia originale, rinominata)
# Regime: TRENDING_BULL / TRENDING_BEAR
# Logica: EMA50/200 + RSI pullback + MTF + scoring multi-fattore
# ---------------------------------------------------------------------------
STRAT_TREND = {
    "name":    "trend_following",
    "enabled": True,
    "regimes": ["trending_bull", "trending_bear"],   # Solo in trend
 
    # Indicatori
    "ema_fast":   50,
    "ema_slow":   200,
    "ema_signal": 21,
    "rsi_period": 14,
    "rsi_oversold":   35,
    "rsi_overbought": 65,
    "atr_period":     14,
    "atr_avg_period": 50,
    "adx_period":     14,
    "bb_period":      20,
    "bb_std":         2.0,
    "volume_ma_period":        20,
    "volume_spike_multiplier": 1.5,
 
    # Scoring
    "min_confidence":  70,
    "min_quality":     65,
    "max_risk_score":  40,
    "score_weights": {
        "trend": 0.35, "momentum": 0.20,
        "volume": 0.20, "structure": 0.15, "volatility": 0.10,
    },
 
    # Risk per trade
    "sl_atr_multiplier": 2,
    "tp_atr_multiplier": 3.5,
    "kelly_fraction":    0.25,
    "breakeven_r":       1.0,
    "trailing_start_r":  2.0,
    "trailing_atr_mult": 1.0,
 
    # Filtri entry
    "session_filter":    ["london", "new_york"],
    "max_spread_pct":    0.05,
    "body_ratio_min":    0.5,
    "fakeout_lookback":  5,
}
 
# ---------------------------------------------------------------------------
# STRATEGIA 2 — PULLBACK TREND
# Regime: TRENDING_BULL / TRENDING_BEAR
# Logica: trend su HTF, entry sul ritracciamento verso EMA20/EMA50 su LTF
# Entry più precisa e meno "in ritardo" rispetto alla trend following pura
# ---------------------------------------------------------------------------
STRAT_PULLBACK = {
    "name":    "pullback_trend",
    "enabled": True,
    "regimes": ["trending_bull", "trending_bear"],   # Solo in trend
 
    # Indicatori (EMA più corte per il pullback)
    "ema_fast":         20,     # EMA20 — livello pullback primario
    "ema_slow":         50,     # EMA50 — livello pullback secondario
    "ema_trend":        200,    # EMA200 — filtro direzione su HTF
    "ema_signal":       9,      # EMA signal per momentum
    "rsi_period":       14,
    "rsi_oversold":     40,     # Più restrittivo — vogliamo RSI non troppo basso
    "rsi_overbought":   60,     # Più restrittivo — RSI non troppo alto
    "rsi_pullback_min": 35,     # RSI minimo accettabile per pullback LONG
    "rsi_pullback_max": 65,     # RSI massimo accettabile per pullback SHORT
    "atr_period":       14,
    "atr_avg_period":   50,
    "adx_period":       14,
    "adx_min":          25,     # Trend deve essere stabilito (ADX > 25)
    "volume_ma_period": 20,
    "bb_period":        20,
    "bb_std":           2.0,
 
    # Scoring — peso maggiore su trend e struttura
    "min_confidence":  55,      # Il punteggio sta in pratica tra 40 e 70
    "min_quality":     65,
    "max_risk_score":  35,
    "score_weights": {
        "trend": 0.40, "momentum": 0.20,
        "volume": 0.15, "structure": 0.20, "volatility": 0.05,
    },
 
    # Risk — SL più stretto (entriamo su pullback, non rincorriamo)
    "sl_atr_multiplier": 1.2,
    "tp_atr_multiplier": 2.5,
    "kelly_fraction":    0.25,
    "breakeven_r":       1.0,
    "trailing_start_r":  1.5,
    "trailing_atr_mult": 0.8,
 
    # Parametri specifici pullback
    "pullback_ema_tolerance": 0.3,   # Price deve essere entro 0.3×ATR dall'EMA
    "min_trend_bars":         10,    # EMA fast > slow da almeno N barre
 
    # Filtri entry
    "session_filter":  ["london", "new_york"],
    "max_spread_pct":  0.04,
    "body_ratio_min":  0.35,
    "fakeout_lookback": 3,
}
 
# ---------------------------------------------------------------------------
# STRATEGIA 3 — MEAN REVERSION
# Regime: RANGING
# Logica: RSI estremo + BB outer band + ADX basso → ritorno alla media
# ---------------------------------------------------------------------------
STRAT_MEAN_REV = {
    "name":    "mean_reversion",
    "enabled": True,
    "regimes": ["ranging"],   # Solo in laterale
 
    # Indicatori
    "ema_mid":          50,     # Media per il "mean" del reversion
    "rsi_period":       14,
    "rsi_oversold":     30,     # Più estremo — vogliamo ipervenduto vero
    "rsi_overbought":   70,     # Più estremo — vogliamo ipercomprato vero
    "atr_period":       14,
    "atr_avg_period":   50,
    "adx_period":       14,
    "adx_max":          25,     # ADX DEVE essere basso (mercato laterale)
    "bb_period":        20,
    "bb_std":           2.0,
    "bb_touch_std":     1.8,    # Prezzo deve toccare almeno 1.8× deviazione
    "volume_ma_period": 20,
    "volume_spike_multiplier": 1.3,
 
    # Scoring — peso maggiore su struttura e momentum (vogliamo RSI estremo)
    "min_confidence":  70,      # Soglia più alta — meno trade ma più precisi
    "min_quality":     65,
    "max_risk_score":  30,
    "score_weights": {
        "trend": 0.10, "momentum": 0.35,   # RSI conta di più
        "volume": 0.15, "structure": 0.30, "volatility": 0.10,
    },
 
    # Risk — TP più stretto (ritorno alla media, non trend infinito)
    "sl_atr_multiplier": 1.8,   # SL più largo — la volatilità può aumentare prima del reversion
    "tp_atr_multiplier": 1.5,   # Non usato per il TP: il target è la EMA centrale
    "tp_from_strategy":  True,
    "kelly_fraction":    0.20,  # Sizing leggermente ridotto
    "breakeven_r":       0.8,
    "trailing_start_r":  1.2,
    "trailing_atr_mult": 0.6,
 
    # Parametri specifici mean reversion
    "max_distance_from_ema_atr": 2.5,  # Prezzo deve essere almeno 2.5×ATR dalla media
    "require_bb_touch":          True, # Prezzo deve toccare la BB esterna
 
    # Filtri entry — più permissivi sull'orario (range si forma in tutte le sessioni)
    "session_filter":  ["london", "new_york", "asian"],
    "max_spread_pct":  0.04,
    "body_ratio_min":  0.3,     # Accettiamo doji — indicano indecisione al livello
    "fakeout_lookback": 5,
}
 
# ---------------------------------------------------------------------------
# STRATEGIA 4 — BREAKOUT
# Regime: LOW_VOL (compressione) → poi HIGH_VOL (espansione)
# Logica: compressione di volatilità (BBW stretta, ATR basso) → rottura
#         del range con volume e ATR in espansione
# ---------------------------------------------------------------------------
STRAT_BREAKOUT = {
    "name":    "breakout",
    "enabled": True,
    "regimes": ["low_vol", "high_vol", "ranging"],  # Entra in compressione, esplode in espansione
 
    # Indicatori
    "ema_fast":         20,
    "ema_slow":         50,
    "atr_period":       14,
    "atr_avg_period":   20,     # Finestra corta — rilevamento rapido espansione
    "adx_period":       14,
    "bb_period":        20,
    "bb_std":           2.0,
    "volume_ma_period": 20,
    "volume_spike_multiplier": 2.0,   # Il breakout DEVE avere volume alto
 
    # Scoring — volume e struttura sono primari
    "min_confidence":  60,      # Alta soglia — i fakeout sono comuni
    "min_quality":     68,
    "max_risk_score":  35,
    "score_weights": {
        "trend": 0.15, "momentum": 0.20,
        "volume": 0.35, "structure": 0.20, "volatility": 0.10,  # Volume pesa di più
    },
 
    # Risk — TP largo (breakout può correre a lungo)
    "sl_atr_multiplier": 1.5,   # SL stretto — sotto il punto di rottura
    "sl_use_swing":      False, # Non al lato opposto del range: annullerebbe il R/R
    "tp_atr_multiplier": 4.0,   # TP largo — lasciamo correre il breakout
    "kelly_fraction":    0.20,  # Sizing ridotto — WR più bassa
    "breakeven_r":       1.5,
    "trailing_start_r":  2.0,
    "trailing_atr_mult": 1.5,   # Trail largo — non uscire troppo presto
 
    # Parametri specifici breakout
    "compression_lookback_bars":  100,   # Compressione: BBW sotto la mediana di queste barre
    "compression_bars_required":  5,     # Almeno 5 barre in compressione
    "atr_expansion_multiplier":   1.3,   # ATR corrente > 1.3× media = espansione
    "breakout_lookback_bars":     20,    # Barre per identificare il range da rompere
    "require_close_outside_range": True, # Il prezzo deve CHIUDERE fuori dal range
 
    # Filtri entry — solo sessioni ad alta liquidità (i breakout fasulli aumentano in Asian)
    "session_filter":  ["london", "new_york"],
    "max_spread_pct":  0.04,
    "body_ratio_min":  0.5,     # La candela di rottura deve avere corpo largo
    "fakeout_lookback": 3,
}
 
# ---------------------------------------------------------------------------
# SELF-IMPROVEMENT — per strategia
# ---------------------------------------------------------------------------
SELF_IMPROVE_ENABLED         = True
SELF_IMPROVE_MODE            = "shadow"  # off | shadow (propone e confronta, non cambia nulla) | active
SELF_IMPROVE_MIN_TRADES      = 20    # Trades minimi per strategia prima di adattarsi
SELF_IMPROVE_MIN_NEW_TRADES  = 10    # Trades nuovi richiesti tra una proposta e la successiva
SELF_IMPROVE_RECENT_TRADES   = 30    # Finestra su cui nasce la proposta
SELF_IMPROVE_MIN_RR          = 1.5   # Una proposta non scende sotto il R/R minimo del RiskEngine
SELF_IMPROVE_ADAPTATION_RATE = 0.05
SELF_IMPROVE_EMA_DECAY       = 0.95
SELF_IMPROVE_RETUNE_HOURS    = 24

# Confronto shadow: dati successivi alla proposta, parametri proposti contro attivi
SELF_IMPROVE_SHADOW_MIN_DAYS     = 30
SELF_IMPROVE_SHADOW_MAX_DAYS     = 120   # Oltre, senza trade a sufficienza, la proposta decade
SELF_IMPROVE_REVIEW_EVERY_DAYS   = 7
SELF_IMPROVE_SHADOW_MIN_TRADES   = 10
SELF_IMPROVE_SHADOW_MIN_GAIN_R   = 0.10  # Miglioramento minimo della media per trade
SELF_IMPROVE_SHADOW_MAX_DD_RATIO = 1.25  # Drawdown massimo rispetto ai parametri attivi

# Rollback dopo l'applicazione
SELF_IMPROVE_ROLLBACK_MIN_TRADES = 15
SELF_IMPROVE_ROLLBACK_MARGIN_R   = 0.20  # Peggioramento tollerato rispetto a prima

SELF_IMPROVE_STATE_FILE = "state/adaptation_{dataset}.json"
SELF_IMPROVE_LOG_FILE   = "state/adaptation_log_{dataset}.jsonl"
 
# Bounds per auto-tuning (per tutte le strategie)
SELF_IMPROVE_BOUNDS = {
    "min_confidence":    (55, 82),
    "sl_atr_multiplier": (0.8, 3.0),
    "tp_atr_multiplier": (1.5, 6.0),
}
 
# ---------------------------------------------------------------------------
# PERFORMANCE WARNINGS
# ---------------------------------------------------------------------------
PERF_MIN_SHARPE_WARN   = 0.5
PERF_MIN_WIN_RATE_WARN = 0.40
PERF_MAX_DD_WARN       = 0.06
PERF_TRACK_FILE        = "state/performance_{dataset}.json"  # Un file per dataset: i risultati non si mescolano
 
# ---------------------------------------------------------------------------
# RUIN PROTECTION
# ---------------------------------------------------------------------------
RUIN_MAX_DAILY_LOSS_PCT      = 3.0
RUIN_MAX_CONSEC_LOSSES       = 4
RUIN_PAUSE_HOURS             = 4
RUIN_VOL_KILL_MULTIPLIER     = 2.5
RUIN_DRAWDOWN_KILL_PCT       = 8.0
RISK_STATE_FILE              = "state/risk_state.json"  # Stato rischio persistente (solo live)

# Gestione SL: passo minimo del trailing (in ATR) e attesa dopo un rifiuto del broker
TRAILING_MIN_STEP_ATR        = 0.05
SL_MODIFY_RETRY_SECONDS      = 30

# Esecuzione ordini
FILL_RISK_TOLERANCE_PCT      = 10.0  # Eccesso di rischio tollerato dopo il riempimento, oltre si chiude
ORDER_VERIFY_ATTEMPTS        = 10    # Tentativi di trovare la posizione dopo l'invio
ORDER_VERIFY_DELAY_SECONDS   = 0.2
PROTECTION_ATTEMPTS          = 3     # Tentativi di applicare SL/TP prima di chiudere
STOP_RESTORE_RETRY_SECONDS   = 5     # Attesa tra i ripristini di uno SL mancante
MAX_TICK_AGE_SECONDS         = 120   # Oltre, il prezzo non basta per decidere una nuova entrata
EMERGENCY_CLOSE_ATTEMPTS     = 3
 
# ---------------------------------------------------------------------------
# NEWS FILTER
# ---------------------------------------------------------------------------
NEWS_FILTER_ENABLED        = False
NEWS_FILTER_MINUTES_BEFORE = 30
NEWS_FILTER_MINUTES_AFTER  = 30
 
# ---------------------------------------------------------------------------
# LOOP
# ---------------------------------------------------------------------------
LOOP_INTERVAL_SECONDS = 60
DB_PATH               = "ai/trades.db"
# ---------------------------------------------------------------------------
# USO CONTINUO
# ---------------------------------------------------------------------------
HEARTBEAT_FILE          = "state/heartbeat.json"
KILL_SWITCH_FILE        = "state/KILL_SWITCH"       # Se esiste, nessuna nuova entrata
STOP_REQUEST_FILE       = "state/STOP_REQUEST"      # Se esiste, il bot si ferma in modo ordinato
BOT_LOCK_FILE           = "state/bot.lock"
SUPERVISOR_LOCK_FILE    = "state/supervisor.lock"
HEARTBEAT_STALE_SECONDS = 300    # Senza battito per questo tempo il bot viene riavviato
STOP_TIMEOUT_SECONDS    = 60     # Oltre questo tempo l'arresto diventa forzato
RESTART_BACKOFF_SECONDS = [10, 30, 60, 120, 300]    # Attese tra riavvii consecutivi
RESTART_RESET_AFTER_SECONDS = 3600  # Dopo un'ora di funzionamento si riparte dalla prima attesa
CONNECTION_LOST_GRACE_SECONDS = 60  # Assenza del terminale oltre la quale parte l'avviso
RECONNECT_INTERVAL_SECONDS    = 60  # Attesa tra i tentativi di riconnessione
ALERT_MIN_INTERVAL_SECONDS = 900    # Avvisi uguali al massimo ogni 15 minuti
ALERT_SEND_TIMEOUT_SECONDS = 10
ALERT_LOG_FILE          = "logs/alerts.log"
SUPERVISOR_LOG_FILE     = "logs/supervisor.log"
BOT_CONSOLE_FILE        = "logs/bot_console.log"

LOG_FILE              = "logs/bot.log"
LOG_LEVEL             = "INFO"
 
# ---------------------------------------------------------------------------
# BACKTESTING
# ---------------------------------------------------------------------------
BT_WALK_FORWARD_FOLDS = 5
BT_OOS_RATIO          = 0.30
BT_MONTE_CARLO_RUNS   = 1000
BT_MC_RUIN_BALANCE_PCT = 10.0    # Rovina: balance sotto questa % del capitale iniziale
BT_HOLDOUT_RATIO      = 0.20     # Parte finale dei dati, usata una sola volta
BT_SLIPPAGE_SPREAD_MULT = 0.5    # Slippage su ingressi e stop, in frazioni dello spread
BT_COMMISSION_PER_LOT_SIDE = {}  # simbolo → commissione per lotto e per lato; il conto demo non ne ha
# Punti aggiunti allo spread storico: le barre riportano meno di quanto si paga aprendo a inizio ora.
# Differenza tra le mediane di tick e barre, 14 giorni sul conto demo fino al 2026-11-04.
BT_SPREAD_ADD_POINTS = {"GBPUSD": 2, "XAUUSD": 6, "XUSTEC": 3, "XUS500": 3, "XUS30": 67}
# Quando il bot è acceso, solo per il backtest: il bot reale non ha limiti di orario.
# A bot spento SL e TP restano sul broker, ma niente nuove entrate, break-even, trailing
# e controlli di rischio. None = sempre acceso.
BT_OPERATING_HOURS = {"timezone": "Europe/Rome", "start_hour": 8, "end_hour": 20, "weekdays": (0, 1, 2, 3, 4)}
BT_RESULTS_DIR        = "backtest/results"
BT_LOG_FILE           = "logs/backtest.log"

# Varianti provate dal walk-forward, per tutte le strategie. La prima è la configurazione attuale.
BT_WF_PARAM_GRID = {
    "min_confidence_offset": [0, 5],
    "tp_atr_scale":          [1.0, 1.25],
}
BT_WF_MIN_IS_TRADES   = 30       # Sotto questa soglia una variante non può essere scelta

# ---------------------------------------------------------------------------
# HELPER — costruisce il config dict per i moduli avanzati
# ---------------------------------------------------------------------------
 
def build_strategy_config(strat: dict) -> dict:
    """
    Converte un blocco di configurazione strategia nel formato dict
    usato da RegimeDetector, ScoringEngine, EntryFilterEngine, RiskEngine.
    """
    return {
        "strategy_name": strat["name"],
        "regime": {
            "adx_trending_threshold":  REGIME_ADX_TRENDING_THRESHOLD,
            "adx_strong_threshold":    REGIME_ADX_STRONG_THRESHOLD,
            "bbw_trending_ratio":      REGIME_BBW_TRENDING_RATIO,
            "atr_high_vol_multiplier": REGIME_ATR_HIGH_VOL_MULTIPLIER,
            "atr_low_vol_multiplier":  REGIME_ATR_LOW_VOL_MULTIPLIER,
            "regime_lookback":         REGIME_LOOKBACK,
        },
        "indicators": {
            "ema_fast":                strat.get("ema_fast", 50),
            "ema_slow":                strat.get("ema_slow", 200),
            "ema_signal":              strat.get("ema_signal", 21),
            "rsi_period":              strat.get("rsi_period", 14),
            "rsi_oversold":            strat.get("rsi_oversold", 35),
            "rsi_overbought":          strat.get("rsi_overbought", 65),
            "atr_period":              strat.get("atr_period", 14),
            "atr_avg_period":          strat.get("atr_avg_period", 50),
            "adx_period":              strat.get("adx_period", 14),
            "bb_period":               strat.get("bb_period", 20),
            "bb_std":                  strat.get("bb_std", 2.0),
            "volume_ma_period":        strat.get("volume_ma_period", 20),
            "volume_spike_multiplier": strat.get("volume_spike_multiplier", 1.5),
        },
        "scoring": {
            "weights":           strat.get("score_weights", {}),
            "min_confidence":    strat.get("min_confidence", 65),
            "min_trade_quality": strat.get("min_quality", 60),
            "max_risk_score":    strat.get("max_risk_score", 40),
            "trending_confidence_boost": 8,
            "ranging_confidence_boost":  5,
        },
        "entry_filters": {
            "fake_breakout_lookback":     strat.get("fakeout_lookback", 5),
            "liquidity_sweep_atr_factor": 0.3,
            "sr_proximity_atr_factor":    0.5,
            "candle_body_ratio_min":      strat.get("body_ratio_min", 0.4),
            "max_spread_pct":             strat.get("max_spread_pct", 0.05),
            "session_filter": {
                "enabled":          True,
                "allowed_sessions": strat.get("session_filter", ["london", "new_york"]),
            },
        },
        "risk": {
            "account_balance":        0.0,
            "max_risk_per_trade_pct": RISK_PER_TRADE_PCT,
            "max_open_positions":     MAX_OPEN_TRADES,
            "atr_sl_multiplier":      strat.get("sl_atr_multiplier", 1.5),
            "atr_tp_multiplier":      strat.get("tp_atr_multiplier", 3.0),
            "sl_use_swing":           strat.get("sl_use_swing", True),
            "kelly_fraction":         strat.get("kelly_fraction", 0.25),
            "kelly_min_capital":      KELLY_MIN_CAPITAL,
            "trailing_stop": {
                "enabled":               True,
                "activation_r_multiple": strat.get("breakeven_r", 1.0),
                "trail_atr_multiplier":  strat.get("trailing_atr_mult", 1.0),
            },
        },
        "ruin_protection": {
            "max_daily_loss_pct":         RUIN_MAX_DAILY_LOSS_PCT,
            "max_consecutive_losses":     RUIN_MAX_CONSEC_LOSSES,
            "pause_hours_after_consec":   RUIN_PAUSE_HOURS,
            "vol_kill_switch_multiplier": RUIN_VOL_KILL_MULTIPLIER,
            "drawdown_kill_switch_pct":   RUIN_DRAWDOWN_KILL_PCT,
        },
        "self_improve": {
            "enabled":                 SELF_IMPROVE_ENABLED,
            "recent_trades":           SELF_IMPROVE_RECENT_TRADES,
            "min_new_trades":          SELF_IMPROVE_MIN_NEW_TRADES,
            "min_rr":                  SELF_IMPROVE_MIN_RR,
            "min_trades_before_adapt": SELF_IMPROVE_MIN_TRADES,
            "adaptation_rate":         SELF_IMPROVE_ADAPTATION_RATE,
            "ema_decay":               SELF_IMPROVE_EMA_DECAY,
            "retune_interval_hours":   SELF_IMPROVE_RETUNE_HOURS,
            "tunable":                 list(SELF_IMPROVE_BOUNDS.keys()),
            "bounds":                  SELF_IMPROVE_BOUNDS,
        },
        "performance": {
            "track_file":        PERF_TRACK_FILE,
            "min_sharpe_warn":   PERF_MIN_SHARPE_WARN,
            "min_win_rate_warn": PERF_MIN_WIN_RATE_WARN,
            "max_drawdown_warn": PERF_MAX_DD_WARN,
        },
        "backtest": {
            "walk_forward_folds": BT_WALK_FORWARD_FOLDS,
            "oos_ratio":          BT_OOS_RATIO,
            "monte_carlo_runs":   BT_MONTE_CARLO_RUNS,
        },
        # Parametri specifici della strategia (passati as-is per logica custom)
        "strategy_params": strat,
    }
 
 
# Nomi sbagliati finiti nello storico → nome corretto
STRATEGY_ALIASES = {"tred_following": "trend_following"}


def canonical_strategy_name(name: str) -> str:
    """Nome registrato della strategia, oppure "unknown" per qualunque altro valore."""
    normalized = str(name or "").strip().lower()
    normalized = STRATEGY_ALIASES.get(normalized, normalized)
    known = {s["name"] for s in (STRAT_TREND, STRAT_PULLBACK, STRAT_MEAN_REV, STRAT_BREAKOUT)}
    return normalized if normalized in known else "unknown"


def max_positions_for(symbol: str) -> int:
    """Posizioni massime su quel simbolo; lo usano bot, strategie e backtest."""
    return MAX_POSITIONS_BY_SYMBOL.get(symbol, MAX_POSITIONS_PER_SYMBOL)


def get_all_strategies() -> list[dict]:
    """
    Restituisce la lista di tutte le strategie abilitate.

    Per aggiungere una nuova strategia:
      1. Definisci il suo blocco STRAT_MYNAME qui in config.py
      2. Aggiungila alla lista _ALL_STRATEGIES qui sotto
      3. Aggiungi la classe in StrategyManager.STRATEGY_REGISTRY
      Nient'altro è necessario — il bot la carica automaticamente.
    """
    _ALL_STRATEGIES = [
        STRAT_TREND,
        STRAT_PULLBACK,
        STRAT_MEAN_REV,
        STRAT_BREAKOUT,
        # Aggiungi nuovi blocchi config qui, es.:
        # STRAT_SCALPING,
        # STRAT_MOMENTUM,
    ]
    return [s for s in _ALL_STRATEGIES if s.get("enabled", True)]
 
 
# ---------------------------------------------------------------------------
# ALIAS di compatibilità
# build_advanced_config() era il nome precedente della funzione.
# Tutti i moduli che la chiamano (risk_manager.py, tracker.py, ecc.)
# continuano a funzionare senza modifiche.
# ---------------------------------------------------------------------------
 
def build_advanced_config() -> dict:
    """Alias di compatibilità per build_strategy_config(STRAT_TREND)."""
    return build_strategy_config(STRAT_TREND)
