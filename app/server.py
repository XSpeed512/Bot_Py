"""
app/server.py
=============
Server locale dell'app. Ascolta solo su questo PC. Ogni comando richiede il codice
generato all'avvio, così una pagina web aperta altrove non può comandare il bot.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
import secrets
import sqlite3
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

import config
from app import services
from app.services import BacktestRunner, CommandError, Mt5Feed

logger = logging.getLogger("app")

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
_STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/lightweight-charts.js": ("lightweight-charts.js", "text/javascript; charset=utf-8"),
}
_MAX_BODY = 16 * 1024


class AppContext:

    def __init__(self, paper: bool = False, feed: Optional[Mt5Feed] = None,
                 backtests: Optional[BacktestRunner] = None):
        self.paper = paper
        self.token = secrets.token_urlsafe(24)
        self.feed = feed or Mt5Feed()
        self.backtests = backtests or BacktestRunner()

    def dataset(self, account: Optional[dict]) -> str:
        return account["dataset"] if account else "demo"


def _status(ctx: AppContext, _query: dict) -> dict:
    account = ctx.feed.account()
    dataset = ctx.dataset(account)
    return {
        **services.status(),
        "account": account,
        "dataset": dataset,
        "today_pnl": services.today_pnl(dataset),
        "freeze": services.freeze_state(),
        "paper_app": ctx.paper,
    }


def _chart(ctx: AppContext, query: dict) -> dict:
    symbol = _one(query, "symbol", config.SYMBOLS[0])
    candles = ctx.feed.candles(symbol, _one(query, "timeframe", "H1"))
    dataset = _one(query, "dataset", ctx.dataset(ctx.feed.account()))
    return {"available": candles is not None, "candles": candles or [],
            "markers": services.trade_markers(dataset, symbol)}


def _positions(ctx: AppContext, _query: dict) -> dict:
    rows = ctx.feed.positions()
    if rows is None:
        return {"available": False, "positions": []}
    names = services.strategy_for_tickets([row["ticket"] for row in rows])
    return {"available": True, "positions": [{**row, "strategy": names.get(row["ticket"])} for row in rows]}


def _equity(ctx: AppContext, _query: dict) -> dict:
    account = ctx.feed.account()
    return {"points": services.equity_curve(ctx.dataset(account), (account or {}).get("balance"))}


def _trades(ctx: AppContext, query: dict) -> dict:
    return services.list_trades(
        dataset=_one(query, "dataset", ctx.dataset(ctx.feed.account())),
        symbol=_one(query, "symbol", ""), strategy=_one(query, "strategy", ""),
        limit=_int(query, "limit", 100), offset=_int(query, "offset", 0),
    )


def _result(_ctx: AppContext, query: dict) -> dict:
    result = services.read_result(_one(query, "id", ""))
    if result is None:
        raise CommandError("Risultato non trovato.")
    return result


_GET: dict[str, Callable[[AppContext, dict], dict]] = {
    "/api/status": _status,
    "/api/chart": _chart,
    "/api/positions": _positions,
    "/api/equity": _equity,
    "/api/trades": _trades,
    "/api/logs": lambda ctx, query: {"logs": services.main_logs()},
    "/api/strategies": lambda ctx, query: services.strategies(ctx.dataset(ctx.feed.account())),
    "/api/backtest": lambda ctx, query: {"state": ctx.backtests.state(), "results": services.list_results()},
    "/api/backtest/result": _result,
    "/api/meta": lambda ctx, query: {"symbols": config.SYMBOLS, "timeframes": list(Mt5Feed.TIMEFRAMES)},
}


def _start_backtest(ctx: AppContext, body: dict) -> dict:
    try:
        years = int(body.get("years", 3))
        balance = float(body["balance"]) if body.get("balance") not in (None, "") else None
    except (TypeError, ValueError):
        raise CommandError("Controlla anni e capitale.") from None
    ctx.backtests.start(years, bool(body.get("walk_forward")), bool(body.get("monte_carlo")), balance)
    return {}


_POST: dict[str, Callable[[AppContext, dict], dict]] = {
    "/api/bot/start": lambda ctx, body: services.start_bot(ctx.paper) or {},
    "/api/bot/stop": lambda ctx, body: services.stop_bot() or {},
    "/api/bot/kill-switch": lambda ctx, body: services.set_kill_switch(bool(body.get("active"))) or {},
    "/api/backtest/start": _start_backtest,
    "/api/backtest/replay": lambda ctx, body: ctx.backtests.start_replay() or {},
    "/api/strategies/create": lambda ctx, body: {"path": services.create_strategy(body.get("name", ""))},
    "/api/mt5/open": lambda ctx, body: ctx.feed.open_terminal() or {},
}


def _one(query: dict, key: str, default: str) -> str:
    return query.get(key, [default])[0]


def _int(query: dict, key: str, default: int) -> int:
    try:
        return int(_one(query, key, str(default)))
    except ValueError:
        return default


class Handler(BaseHTTPRequestHandler):
    ctx: AppContext

    def log_message(self, *_args) -> None:
        pass

    def _host_ok(self) -> bool:
        """Blocca le pagine web che si fingono questo server cambiando il proprio dominio."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        return host in ("127.0.0.1", "localhost")

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

    def _run(self, action: Callable, argument: dict) -> None:
        try:
            self._json(200, action(self.ctx, argument))
        except CommandError as exc:
            self._json(400, {"error": str(exc)})
        except sqlite3.Error:
            logger.exception("Errore del DB")
            self._json(503, {"error": "Database non disponibile."})
        except Exception:
            logger.exception("Errore del server dell'app")
            self._json(500, {"error": "Errore interno dell'app."})

    def do_GET(self) -> None:
        if not self._host_ok():
            self._json(403, {"error": "Host non consentito."})
            return
        url = urlparse(self.path)
        if url.path in _GET:
            self._run(_GET[url.path], parse_qs(url.query))
        elif url.path in _STATIC_FILES:
            name, content_type = _STATIC_FILES[url.path]
            with open(os.path.join(STATIC_DIR, name), "rb") as fh:
                body = fh.read()
            if name == "index.html":
                body = body.replace(b"__APP_TOKEN__", self.ctx.token.encode("ascii"))
            self._send(200, body, content_type)
        else:
            self._json(404, {"error": "Pagina non trovata."})

    def do_POST(self) -> None:
        if not self._host_ok() or not secrets.compare_digest(
            self.headers.get("X-App-Token") or "", self.ctx.token
        ):
            self._json(403, {"error": "Comando non autorizzato."})
            return
        action = _POST.get(urlparse(self.path).path)
        if action is None:
            self._json(404, {"error": "Comando sconosciuto."})
            return
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if size > _MAX_BODY:
                raise ValueError
            body = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self._json(400, {"error": "Richiesta non valida."})
            return
        self._run(action, body)


def create_server(ctx: AppContext, port: int = 0) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"ctx": ctx})
    return ThreadingHTTPServer(("127.0.0.1", port), handler)
