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
├── requirements.txt
│
├── strategy/
│   ├── entry_strategy.py        ← Full signal pipeline (regime→MTF→score→filter→risk)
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
│   └── historical_runner.py     ← Command line entry point; results saved in backtest/results/
│
├── news/
│   └── news_filter.py           ← Economic calendar filter (stub, ready to integrate)
│
├── utils/
│   └── logger.py                ← Rotating file + console logger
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

RISK_PER_TRADE_PCT   = 1.0   # Max % of balance risked per trade
MAX_OPEN_TRADES      = 3
SCORE_MIN_CONFIDENCE = 65    # Minimum signal confidence (0–100) to enter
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

**Avvio automatico all'accesso a Windows** (`-Remove` per toglierlo). Il bot parte solo con l'utente collegato e il PC acceso:

```bash
powershell -ExecutionPolicy Bypass -File ops\install_autostart.ps1
```

**Avvisi su Telegram:** impostare le variabili d'ambiente `BOT_TELEGRAM_TOKEN` e `BOT_TELEGRAM_CHAT_ID`.
Senza, gli avvisi finiscono solo in `logs/alerts.log`.

---

## How It Works — Signal Pipeline

Every 60 seconds (configurable via `LOOP_INTERVAL_SECONDS`), for each symbol:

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
   SL   = entry ± 1.5 × ATR
   TP   = entry ± 3.0 × ATR  (minimum 2:1 R/R enforced)
   Size = Kelly(0.25) × (balance × 1% risk) / SL distance
         ↓
7. Ruin Protection Checks
   Daily loss < 3%?  Max drawdown < 8%?
   ATR ratio < 2.5×? Consecutive losses < 4?
         ↓
8. Execute Order on MT5
```

---

## Risk Management Parameters

| Parameter | Default | Description |
|---|---|---|
| `RISK_PER_TRADE_PCT` | 1.0% | Maximum balance at risk per trade |
| `MAX_OPEN_TRADES` | 3 | Maximum simultaneous positions |
| `SL_ATR_MULTIPLIER` | 1.5 | Stop loss = entry ± ATR × this |
| `TP_ATR_MULTIPLIER` | 3.0 | Take profit = entry ± ATR × this |
| `KELLY_FRACTION` | 0.25 | Fraction of full Kelly sizing (conservative) |
| `BREAKEVEN_R` | 1.0 | Move SL to break-even after +1R profit |
| `TRAILING_START_R` | 2.0 | Activate trailing stop after +2R profit |
| `RUIN_MAX_DAILY_LOSS_PCT` | 3.0% | Halt trading for the rest of the day |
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

Known limits: profit conversion uses today's exchange rate and swaps use today's values, so historical amounts are approximate while R-multiples are not. M1 depth depends on the terminal's "Max bars in chart" setting.

---

## Configuration Reference

All parameters live in `config.py`. The most commonly adjusted sections:

```python
# ── Credentials ────────────────────────────────────────────
MT5_LOGIN    = 0
MT5_PASSWORD = ""
MT5_SERVER   = ""

# ── Instruments & Timeframes ───────────────────────────────
SYMBOLS       = ["EURUSD", "GBPUSD", "XAUUSD", "XUSTEC", "XUS500", "XUS30"]
TIMEFRAME     = mt5.TIMEFRAME_H1    # LTF entry
TIMEFRAME_HTF = mt5.TIMEFRAME_H4   # HTF trend

# ── Regime Detection ───────────────────────────────────────
REGIME_ADX_TRENDING_THRESHOLD  = 25
REGIME_BBW_TRENDING_RATIO      = 1.0
REGIME_ATR_HIGH_VOL_MULTIPLIER = 1.5

# ── Confidence Scoring ─────────────────────────────────────
SCORE_MIN_CONFIDENCE = 65   # 0–100
SCORE_MIN_QUALITY    = 60
SCORE_MAX_RISK       = 40

# ── Entry Filters ──────────────────────────────────────────
SESSION_FILTER_ENABLED = True
SESSION_ALLOWED        = ["london", "new_york"]
FILTER_MAX_SPREAD_PCT  = 0.05

# ── Risk ───────────────────────────────────────────────────
RISK_PER_TRADE_PCT  = 1.0
SL_ATR_MULTIPLIER   = 1.5
TP_ATR_MULTIPLIER   = 3.0
KELLY_FRACTION      = 0.25

# ── Loop ───────────────────────────────────────────────────
LOOP_INTERVAL_SECONDS = 60
```

---

## Important Notes

- **Always test on a demo account first.** Run in `--paper` mode for at least 1–2 weeks and verify signals look sensible before enabling live orders.
- The **self-improvement system requires 30 completed trades** before it starts adapting parameters. Be patient — the system gets smarter over time.
- The **news filter** (`news/news_filter.py`) is a placeholder ready for integration. Connect a real economic calendar API (e.g. Forex Factory, Trading Economics) before trading high-impact news events.
- Position sizing uses a **0.25 Kelly fraction** — conservative by design. Full Kelly is theoretically optimal but in practice leads to large drawdowns; the fraction adds a meaningful safety buffer.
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

## RIEPILOGO BACKTESTING STORICO


  EURUSD: 19 trade | WR=68% | R=9.32
    • trend_following          3 trade | WR=100% | E=+1.000R
    • breakout                16 trade | WR=62% | E=+0.395R

  GBPUSD: 11 trade | WR=64% | R=3.00
    • trend_following          1 trade | WR=100% | E=+1.000R
    • breakout                10 trade | WR=60% | E=+0.200R

  XAUUSD: 61 trade | WR=72% | R=35.46
    • trend_following         56 trade | WR=71% | E=+0.570R
    • breakout                 5 trade | WR=80% | E=+0.705R

  XUSTEC: 112 trade | WR=66% | R=56.49
    • trend_following        101 trade | WR=67% | E=+0.543R
    • breakout                11 trade | WR=55% | E=+0.153R

  XUS500: 37 trade | WR=46% | R=2.70
    • trend_following         28 trade | WR=43% | E=+0.032R
    • breakout                 9 trade | WR=56% | E=+0.200R

  XUS30: 49 trade | WR=69% | R=28.45
    • trend_following         30 trade | WR=63% | E=+0.467R
    • breakout                19 trade | WR=79% | E=+0.761R

  Statistiche per-strategia nel tracker:
    • breakout                70 trade | WR=66% | adatt=✅ pronta
    • pullback_trend           3 trade | WR=33% | adatt=⏳ 3/20
    • trend_following        292 trade | WR=56% | adatt=✅ pronta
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
