# AdaptiveBot — Algorithmic Trading Bot for MetaTrader 5

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/)
[![MetaTrader 5](https://img.shields.io/badge/broker-MetaTrader%205-blueviolet)](https://www.metatrader5.com/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

An institutional-grade adaptive algorithmic trading system built on MetaTrader 5. Combines multi-timeframe trend analysis, market regime detection, a modular confidence scoring engine, and a self-improvement loop that tunes its own parameters over time — all without external AI APIs.

---

## Features

| Module | Description |
|---|---|
| **Market Regime Detection** | Classifies each market as trending bull/bear, ranging, high-vol, or low-vol using ADX, Bollinger Band Width, and ATR ratio |
| **Multi-Timeframe Engine** | Validates trade direction on H4 (trend bias) before entering on H1 (precision entry) |
| **Confidence Scoring Engine** | Replaces binary BUY/SELL logic with a 0–100 weighted score across 5 components: trend, momentum, volume, structure, volatility |
| **Smart Entry Filters** | 7 filters: fake breakout detection, liquidity sweep, S/R proximity, candle structure, MACD confirmation, spread guard, session filter |
| **Adaptive Risk Engine** | ATR-based SL/TP, volatility-adjusted Kelly fraction sizing, trailing stop, break-even |
| **Risk-of-Ruin Protection** | Daily loss limit, consecutive loss circuit breaker, volatility kill-switch, drawdown halt |
| **Self-Improvement Loop** | Tracks win rate, expectancy, Sharpe, drawdown per setup type. Proposes changes that go live only after a comparison on new data |
| **Trade Reconciliation** | On restart, recovers trades closed while the bot was offline directly from MT5 history |
| **SQLite Trade Journal** | Trading and historical backtest trades share the `trades` table; `source` distinguishes them |
| **Backtesting Framework** | Portfolio simulator sharing the live risk logic, walk-forward validation + Monte Carlo simulation with out-of-sample protection |

---

## Supported Instruments

Tested and configured for:

- `EURUSD` `GBPUSD` — Forex majors
- `XAUUSD` — Gold
- `XUSTEC` `XUS500` `XUS30` — US equity indices

Any MT5 instrument can be added to `config.py`.

---

## Project Structure

```
AdaptiveBot/
│
├── main.py                      ← Entry point, main trading loop
├── config.py                    ← All parameters (edit this to configure)
├── config_local.example.py      ← Template for config_local.py (MT5 credentials, not in git)
├── AdaptiveBot.bat              ← Opens the desktop app
├── requirements.txt
│
├── strategy/
│   ├── strategy_manager.py      ← Runs every enabled strategy on each new H1 candle
│   ├── base_strategy.py         ← Base class and TradeSignal
│   ├── trend_following.py, pullback_trend.py, mean_reversion.py, breakout.py
│   ├── sessions.py              ← Trading sessions (London, New York, Asian)
│   ├── regime.py                ← Market regime detector (ADX, BBW, ATR)
│   └── mtf.py                   ← Multi-timeframe alignment engine
│
├── signals/
│   ├── scoring.py               ← Modular confidence scoring engine (0–100)
│   └── filters.py               ← 7 smart entry filters
│
├── risk/
│   ├── risk_manager.py          ← Translates risk params to MT5 lot sizes
│   ├── risk_engine.py           ← Core ATR/Kelly/ruin-protection logic
│   ├── sizing.py                ← Position size from the loss MT5 computes at the stop
│   └── position_manager.py      ← Break-even and trailing stop management
│
├── execution/
│   ├── broker_connector.py      ← All MT5 API calls (orders, history, positions)
│   └── reconciliation.py        ← DB/MT5 alignment, at startup and during the loop
│
├── data/
│   └── market_data.py           ← MT5 OHLCV feed, indicators, account info
│
├── self_improve/
│   ├── tracker.py               ← Performance stats per dataset + parameter proposals
│   ├── adaptation.py            ← Shadow comparison, applying changes, rollback, change log
│   └── shadow_review.py         ← Replays current and proposed parameters in a separate process
│
├── ai/
│   ├── learning_module.py       ← SQLite trade journal
│   └── trades.db                ← Trade database (auto-created on first run)
│
├── backtest/
│   ├── portfolio.py             ← Portfolio simulator sharing risk and position logic with the live loop
│   ├── engine.py                ← Metrics, walk-forward, Monte Carlo
│   ├── fx.py                    ← Historical exchange rates for amounts in account currency
│   ├── demo_replay.py           ← Replays the demo and compares it trade by trade
│   └── historical_runner.py     ← Command line entry point; results saved in backtest/results/
│
├── ops/
│   ├── supervisor.py            ← Restarts the bot after a crash or a missing heartbeat
│   └── runtime.py               ← Heartbeat, kill switch, stop request, single instance
│
├── app/                         ← Local desktop app (dashboard, trades, strategies, backtest)
│
├── news/
│   └── news_filter.py           ← Placeholder, disabled (NEWS_FILTER_ENABLED = False)
│
├── utils/
│   ├── logger.py                ← Rotating file + console logger
│   ├── alerts.py                ← Alerts to logs/alerts.log (Telegram optional)
│   └── server_time.py           ← MT5 server time ↔ UTC, shared by bot and backtest
│
├── tests/                       ← Unit tests: python -m unittest discover -s tests -t .
│
└── logs/
    └── bot.log                  ← Runtime log (auto-created, rotates at 10 MB)
```

---

## Quick Start

### 1. Requirements

- Python 3.10 or higher
- MetaTrader 5 terminal installed and running
- A demo account (strongly recommended before any live trading)

```bash
pip install -r requirements.txt
```

### 2. Configure

Copy `config_local.example.py` to `config_local.py` and set your MT5 credentials there.
`config_local.py` is excluded from git: never commit it. Without it, the bot uses the
session already open in the MT5 terminal.

```python
MT5_LOGIN    = 1234567           # Your MT5 account number
MT5_PASSWORD = "your_password"
MT5_SERVER   = "ICMarkets-Demo"  # Your broker's server name
```

Optionally adjust symbols and risk parameters:

```python
SYMBOLS = ["EURUSD", "GBPUSD", "XAUUSD", "XUSTEC", "XUS500", "XUS30"]

RISK_PER_TRADE_PCT   = 1.0     # Max % of capital risked per trade
KELLY_MIN_CAPITAL    = 1000.0  # Below this capital the Kelly fraction is not applied
MAX_OPEN_TRADES      = 4
# Minimum confidence, SL/TP multipliers and Kelly fraction are per strategy:
# see the STRAT_TREND, STRAT_PULLBACK, STRAT_MEAN_REV and STRAT_BREAKOUT blocks.
```

### 3. Run in Paper Mode (recommended first)

Logs all signals to console and `logs/bot.log` without placing any real orders:

```bash
python main.py --paper
```

Sample output:
```
[PAPER] EURUSD SELL | entry=1.08432 SL=1.08691 TP=1.07954 | 0.03 lots | conf=71.3 | regime=trending_bear
```

### 4. Run Live

```bash
python main.py
```

### 5. Uso continuo

Il supervisore tiene acceso il bot: lo riavvia se si chiude per errore o se per 5 minuti non dà il battito.
Pause e blocchi del rischio sono su file, quindi un riavvio non li azzera.

```bash
ops\start_bot.bat
```

| Comando | Effetto |
|---|---|
| `python -m ops.supervisor --stop` | Ferma bot e supervisore in modo ordinato |
| `python main.py --status` | Stato del bot, del conto e dei blocchi |
| `python main.py --kill-switch on` | Blocca le nuove entrate, anche dopo un riavvio; le posizioni aperte restano gestite |
| `python main.py --kill-switch off` | Riabilita le nuove entrate |

Il kill switch non chiude le posizioni aperte: per farlo si usa il terminale MT5.

**Avvio automatico all'accesso a Windows** (opzionale, attualmente non usato; `-Remove` per toglierlo). Il bot parte solo con l'utente collegato e il PC acceso:

```bash
powershell -ExecutionPolicy Bypass -File ops\install_autostart.ps1
```

**Avvisi su Telegram** (opzionale, attualmente non usato): impostare le variabili d'ambiente `BOT_TELEGRAM_TOKEN` e `BOT_TELEGRAM_CHAT_ID`.
Senza, gli avvisi finiscono solo in `logs/alerts.log`.

---

## How It Works — Signal Pipeline

The loop runs every second (open positions are managed continuously). New signals are evaluated only when a new H1 candle closes, for each symbol and each enabled strategy. The values below are typical: weights, thresholds and multipliers are set per strategy in `config.py`.

```
1. Download H4 (HTF) + H1 (LTF) OHLCV from MT5
         ↓
2. Regime Detection (ADX + Bollinger Band Width + ATR ratio)
   → trending_bull | trending_bear | ranging | high_vol | low_vol
         ↓
3. Multi-Timeframe Alignment
   → HTF bias must match LTF bias, otherwise skip
         ↓
4. Confidence Scoring (0–100)
   Trend score     × 0.30
   + Momentum score  × 0.20
   + Volume score    × 0.20
   + Structure score × 0.15
   + Volatility score× 0.15
   = final confidence
         ↓
5. Smart Entry Filters (7 checks)
   Fake breakout detected?          → Reject
   Liquidity sweep in our favour?   → Confidence +8
   Near key S/R level?              → Confidence +6
   Weak candle (doji / inside bar)? → Reject
   Spread too wide?                 → Reject
   Outside London / NY session?     → Reject
   MACD disagrees?                  → Confidence -5
         ↓
6. Risk Management
   SL   = entry ± ATR × sl_atr_multiplier (1.2–2.0 by strategy)
   TP   = entry ± ATR × tp_atr_multiplier (minimum 1.5 R/R enforced)
   Budget = capital × 1% × confidence factor (0.6–1.0) × Kelly (0.25 or 0.20 by strategy;
            not applied below KELLY_MIN_CAPITAL). Capital = the lower of balance and equity
   Size = largest lot whose loss at the stop, computed by MT5, fits the budget.
          If even the minimum lot exceeds it, the trade is rejected, never forced.
         ↓
7. Ruin Protection Checks
   Daily loss < 3%?  Weekly loss < 5%?  Max drawdown < 8%?
   ATR ratio < 2.5×? Consecutive losses < 4?
         ↓
8. Execute Order on MT5
```

---

## Risk Management Parameters

| Parameter | Default | Description |
|---|---|---|
| `RISK_PER_TRADE_PCT` | 1.0% | Maximum capital at risk per trade, before confidence and Kelly reductions |
| `KELLY_MIN_CAPITAL` | 1000 | Below this capital the Kelly fraction is not applied |
| `MAX_OPEN_TRADES` | 4 | Maximum simultaneous positions |
| `MAX_POSITIONS_PER_SYMBOL` | 2 | Maximum positions on the same symbol (different strategies) |
| `MAX_POSITIONS_BY_SYMBOL` | `{"XAUUSD": 1}` | Exceptions to the limit above: one gold position at a time |
| `sl_atr_multiplier` | 1.2–2.0 | Per strategy: stop loss = entry ± ATR × this |
| `tp_atr_multiplier` | 2.5–4.0 | Per strategy: take profit = entry ± ATR × this (Mean Reversion targets the central EMA) |
| `kelly_fraction` | 0.25 / 0.20 | Per strategy: fraction of full Kelly sizing (conservative) |
| `breakeven_r` | 0.8–1.5 | Per strategy: move SL to break-even after this profit in R |
| `trailing_start_r` | 1.2–2.0 | Per strategy: activate the trailing stop after this profit in R |
| `RUIN_MAX_DAILY_LOSS_PCT` | 3.0% | Halt trading for the rest of the day |
| `WEEKLY_LOSS_LIMIT_PCT` | 5.0% | Halt trading for the rest of the week |
| `RUIN_MAX_CONSEC_LOSSES` | 4 | Pause 4 hours after 4 consecutive losses |
| `RUIN_DRAWDOWN_KILL_PCT` | 8.0% | Emergency halt if account drawdown exceeds this |

---

## Self-Improvement

After a minimum of 20 trades per strategy (`SELF_IMPROVE_MIN_TRADES`), and at most every 24 hours with 10 new trades, the bot may propose a change to these parameters. Nothing changes at this point:

| Parameter | Allowed Range |
|---|---|
| `min_confidence` | 55 – 82 |
| `sl_atr_multiplier` | 0.8 – 3.0 |
| `tp_atr_multiplier` | 1.5 – 6.0 |

Each proposal moves a parameter by at most **5%** (`SELF_IMPROVE_ADAPTATION_RATE`) and then goes through these steps (`self_improve/adaptation.py`):

1. **Shadow**: after 30 days, a separate process replays the period since the proposal with current and proposed parameters, so the proposal is judged on data it has not seen.
2. **Decision**: the proposal must have enough trades and a better result per trade, without a much larger drawdown.
3. **Applied or recorded**: `SELF_IMPROVE_MODE = "active"` applies it; `"shadow"`, the default, only records the outcome; `"off"` disables everything.
4. **Rollback**: if the trades after a change are clearly worse than before, the previous parameters return.

Every step is appended to `state/adaptation_log_<dataset>.jsonl`. Applied parameters are stored in `state/adaptation_<dataset>.json`, survive restarts and are dropped if the matching values in `config.py` change. `config.py` itself is never modified.

Results are kept apart by dataset: `state/performance_demo.json` and `state/performance_live.json` are chosen from the MT5 account type, and the `dataset` column in `ai/trades.db` also distinguishes `backtest`, `out_of_sample` and `demo_legacy` (demo trades from before the strategy fixes).

Additionally, setups with a strong track record in the current dataset receive a **lower confidence threshold**, while consistently underperforming setups receive a **higher threshold**. The backtest applies the same rule, and live changes are recorded in the same log.

---

## Trade Reconciliation

At startup and every 10 seconds the bot aligns the SQLite database with MT5:

1. Reads all `OPEN` trades from the database and compares them against current MT5 positions (nothing is inferred if MT5 does not answer)
2. For trades no longer open, aggregates all the deals of the position from MT5 history, including partial closes
3. Closes the row only once the whole volume is confirmed closed; otherwise it stays `OPEN` and is retried
4. Records net PnL (profit, commission, swap, fee), average entry and exit prices, UTC close time, net R-multiple and exit reason, taken from the closing deal (`take_profit` / `stop_loss` / `trailing_stop` / `manual` / `bot_close` / `stop_out` / `other`)
5. Updates the performance tracker and the consecutive-loss counter once per closed trade
6. Adopts bot positions missing from the database, with strategy `unknown`

---

## Performance Metrics Tracked

- **Win rate** — percentage of profitable trades
- **Expectancy** — average R-multiple per trade
- **Profit factor** — gross profit / gross loss
- **Maximum drawdown** — peak-to-trough loss
- **Current drawdown** — distance from current equity to peak
- **Sharpe ratio** — annualised, R-multiple based
- **Per-setup breakdown** — win rate and EMA-weighted score per regime × direction combination

All metrics are logged every time a trade closes and warnings are triggered if:
- Win rate drops below 40%
- Sharpe ratio drops below 0.5
- Current drawdown exceeds 6%

---

## Backtesting

```bash
python -m backtest.historical_runner --years 3
python -m backtest.historical_runner --years 3 --walk-forward --monte-carlo
python -m backtest.historical_runner --years 3 --balance 50000
python -m backtest.historical_runner --years 3 --exclude-holdout   # While changing strategies: keeps the last 20% unseen
```

Data comes from the running MT5 terminal, read-only. Results go to `backtest/results/<timestamp>/`
(`summary.json`, `trades.csv`, `equity.csv`) and the log to `logs/backtest.log`. The live files
`state/performance_*.json` and `state/risk_state.json` are never touched; `ai/trades.db` is written only
with `--save-db`, with `source = 'backtest'`.

The simulator replays all symbols on one account and one timeline, through the same `StrategyManager`,
`RiskManager`, sizing and break-even/trailing code as the live loop:
- **Entry** at the open of the bar after the signal, with spread and slippage; only closed H1 and native H4 bars reach the strategies
- **Costs**: historical spread, slippage (`BT_SLIPPAGE_SPREAD_MULT`), swap from the symbol settings, commission (`BT_COMMISSION_PER_LOT_SIDE`)
- **Account**: dynamic balance and equity, global position limits, margin, daily and weekly limits, pauses and the drawdown kill switch on simulated time
- **SL and TP in the same bar**: resolved with M1 candles; without them, or if one M1 candle touches both, the stop wins

The report breaks results down by strategy, symbol and regime, and shows each strategy before and after costs.

The framework adds:
- **Walk-forward validation** — rolling in-sample windows choose parameters from `BT_WF_PARAM_GRID`, contiguous out-of-sample windows use them, and a final holdout runs once
- **Monte Carlo simulation** — resamples trades with position size following the current balance; ruin is the balance falling below `BT_MC_RUIN_BALANCE_PCT`, reported apart from the kill switch drawdown
- **Overfitting score** — flags parameters whose in-sample performance degrades out-of-sample

Known limits: amounts are converted with historical exchange rates, but margin and swaps use today's values. Historical spreads are raised by `BT_SPREAD_ADD_POINTS`, measured on recent demo ticks. `BT_OPERATING_HOURS` simulates the hours the bot is switched on (default 8-20 Rome time, Monday to Friday; `None` = always on). M1 depth depends on the terminal's "Max bars in chart" setting.

---

## Configuration Reference

All parameters live in `config.py`. The most commonly adjusted sections:

```python
# ── Credentials: in config_local.py, never in config.py ────

# ── Instruments & Timeframes ───────────────────────────────
SYMBOLS       = ["EURUSD", "GBPUSD", "XAUUSD", "XUSTEC", "XUS500", "XUS30"]
TIMEFRAME     = mt5.TIMEFRAME_H1    # LTF entry
TIMEFRAME_HTF = mt5.TIMEFRAME_H4   # HTF trend

# ── Regime Detection ───────────────────────────────────────
REGIME_ADX_TRENDING_THRESHOLD  = 25
REGIME_BBW_TRENDING_RATIO      = 1.0
REGIME_ATR_HIGH_VOL_MULTIPLIER = 1.5

# ── Strategies: STRAT_TREND, STRAT_PULLBACK, STRAT_MEAN_REV, STRAT_BREAKOUT ──
# Each block holds its own min_confidence, score weights, session_filter,
# max_spread_pct, SL/TP multipliers, kelly_fraction, break-even and trailing.

# ── Risk ───────────────────────────────────────────────────
RISK_PER_TRADE_PCT       = 1.0
KELLY_MIN_CAPITAL        = 1000.0
MAX_OPEN_TRADES          = 4
MAX_POSITIONS_PER_SYMBOL = 2
RUIN_MAX_DAILY_LOSS_PCT  = 3.0  # DAILY_LOSS_LIMIT_PCT is not used
WEEKLY_LOSS_LIMIT_PCT    = 5.0
```

---

## Important Notes

- **Always test on a demo account first.** Run in `--paper` mode for at least 1–2 weeks and verify signals look sensible before enabling live orders.
- The **self-improvement system needs 20 closed trades per strategy** before it proposes changes, and with `SELF_IMPROVE_MODE = "shadow"` (the default) it only compares and records them.
- The **news filter** (`news/news_filter.py`) is a disabled placeholder (`NEWS_FILTER_ENABLED = False`). It is kept for possible future use; no news source is planned for now.
- Position sizing uses a **0.25 or 0.20 Kelly fraction** depending on the strategy, conservative by design. Below `KELLY_MIN_CAPITAL` the fraction is not applied. Even then the trade is rejected when the minimum lot would lose more than the budget: on very small accounts most signals are skipped.
- The bot uses **H4 for trend direction and H1 for entries**. If you change timeframes, adjust `CANDLES_LOOKBACK` and `CANDLES_LOOKBACK_HTF` accordingly to ensure enough bars are available for all indicators.

---

## Changelog

### v2.0 — June 2026
**New features:**
- Full adaptive architecture: regime detection, MTF engine, 5-component scoring engine, 7 entry filters, adaptive risk engine, self-improvement loop, trade reconciliation

**Bug fixes:**
- Fixed ADX calculation producing values > 100 (Wilder smoothing was not normalised by period length)
- Fixed confidence score going negative in ranging regime with high ADX values
- Fixed PnL calculation using hardcoded 100,000 contract size — now uses MT5 `symbol_info` for correct sizing on Gold and indices
- Fixed MT5 history lookup window (60 days → 400 days) so offline-closed trades are always found
- Fixed open positions count passed to risk engine (was always hardcoded to 0)
- Fixed `exit_price` missing from trade database — added column with safe migration
- Fixed `_active_signals` losing trade ticket reference across loop iterations
- Added missing `__init__.py` files to `self_improve/`, `signals/`, `backtest/`
- Removed accidental duplicate file `data/market__data.py`

### v1.0 — Original
- EMA50/200 trend following + RSI pullback + ATR volatility filter on MT5

---

## License

MIT License — free to use, modify, and distribute.

---

## Risultati

Il riepilogo che stava qui veniva da un backtest precedente alle correzioni dell'audit e non era più valido.
I risultati attuali sono in `backtest/results/` e nella pagina Backtest dell'app; il confronto con la demo
si ottiene con `python -m backtest.demo_replay`.

## 6. App

Doppio clic su `AdaptiveBot.bat`, oppure `python -m app`. La finestra mostra stato, grafici con i dati del conto MT5, posizioni, storico trade, strategie e backtest.

- L'app non invia ordini e legge il DB in sola lettura. Avvia, Ferma e Kill switch usano gli stessi meccanismi della riga di comando.
- Chiudere la finestra non ferma il bot. Un backtest in corso invece si interrompe.
- Durante la demo le strategie sono in sola lettura. `app/frozen.json` contiene le impronte della configurazione congelata.
- `python -m app --paper`: il bottone Avvia parte in paper mode.
- `python -m app --no-window --port 8765`: solo il server, da aprire nel browser.

### Confronto con la demo

```
python -m backtest.demo_replay
```

Rigioca la demo nel simulatore partendo dal primo avvio reale: usa il saldo di allora, la storia delle strategie vuota come il bot e solo le ore in cui il bot era acceso, ricavate da `logs/alerts.log`. Poi confronta i trade uno per uno: uguali, diversi, solo nella demo, solo nel backtest. Dall'app si lancia con "Confronta con la demo" nella pagina Backtest.

Il backtest di 3 anni non serve per il confronto trade per trade. La soglia di confidence si adatta alla storia di ogni strategia, quindi un backtest che ha alle spalle anni di trade decide diversamente da una demo appena iniziata.
