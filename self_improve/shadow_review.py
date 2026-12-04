"""
self_improve/shadow_review.py
=============================
Confronto tra parametri attivi e parametri proposti, sui dati successivi alla proposta.

Lo avvia AdaptationManager in un processo separato, perché una simulazione non deve
fermare il loop che gestisce le posizioni. Dal terminale MT5 legge soltanto.

Si simula la sola strategia interessata: i limiti di portafoglio dipendono dalle altre
strategie e confonderebbero il confronto tra le due varianti.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import sys

_DAYS_PER_YEAR = 365.25


def main() -> None:
    parser = argparse.ArgumentParser(description="Confronto shadow di una strategia")
    parser.add_argument("--strategy", required=True)
    parser.add_argument("--from", dest="start", required=True, help="Istante della proposta (ISO, UTC)")
    parser.add_argument("--active", required=True, help="Blocco parametri attivo (JSON)")
    parser.add_argument("--candidate", required=True, help="Blocco parametri proposto (JSON)")
    parser.add_argument("--balance", type=float, required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    import config
    config.LOG_FILE  = config.BT_LOG_FILE
    config.LOG_LEVEL = "ERROR"

    import MetaTrader5 as mt5

    from backtest.engine import compute_metrics
    from backtest.historical_runner import HistoricalRunner, fetch_m1
    from backtest.portfolio import PortfolioSimulator, utc_to_server

    start = datetime.fromisoformat(args.start)
    years = (datetime.now(tz=timezone.utc) - start).total_seconds() / 86400 / _DAYS_PER_YEAR

    if not mt5.initialize():
        print(f"Impossibile collegarsi a MT5: {mt5.last_error()}", file=sys.stderr)
        sys.exit(1)
    try:
        data, _, end = HistoricalRunner(years=years, verbose=False)._load_data()

        def metrics(block: dict) -> dict:
            result = PortfolioSimulator(
                data, args.balance, strategy_blocks=[block], m1_fetcher=fetch_m1,
            ).run(utc_to_server(start), end)
            return compute_metrics(result.trades, result.equity_curve, args.balance)

        output = {
            "strategy":  args.strategy,
            "active":    metrics(json.loads(args.active)),
            "candidate": metrics(json.loads(args.candidate)),
        }
    finally:
        mt5.shutdown()

    tmp_path = f"{args.output}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(output, fh)
    os.replace(tmp_path, args.output)


if __name__ == "__main__":
    main()
