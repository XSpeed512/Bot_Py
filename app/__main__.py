"""
Avvio dell'app:
  python -m app              apre la finestra
  python -m app --paper      il bottone Avvia parte in paper mode
  python -m app --no-window  solo il server, da aprire nel browser (--port per fissare la porta)

Chiudere la finestra chiude l'app, non il bot.
"""

from __future__ import annotations

import argparse
import logging
from logging.handlers import RotatingFileHandler
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import webbrowser

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_EDGE_PATHS = (
    os.path.join(os.environ.get("PROGRAMFILES(X86)", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
    os.path.join(os.environ.get("PROGRAMFILES", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
)


def _configure_logging() -> None:
    os.makedirs("logs", exist_ok=True)
    handler = RotatingFileHandler("logs/app.log", maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-8s | %(message)s"))
    logging.getLogger("app").addHandler(handler)
    logging.getLogger("app").setLevel(logging.INFO)


def _open_window(url: str) -> bool:
    """Edge in modalità app, con un profilo proprio: la finestra si chiude senza toccare il browser."""
    edge = next((path for path in _EDGE_PATHS if os.path.exists(path)), None)
    if edge is None:
        return False
    profile = tempfile.mkdtemp(prefix="adaptive_bot_app_")
    try:
        subprocess.run([
            edge, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1440,900",
            "--no-first-run", "--no-default-browser-check",
        ])
    finally:
        shutil.rmtree(profile, ignore_errors=True)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="App di AdaptiveBot")
    parser.add_argument("--paper", action="store_true", help="Il bottone Avvia parte in paper mode")
    parser.add_argument("--no-window", action="store_true", help="Non apre la finestra")
    parser.add_argument("--port", type=int, default=0, help="Porta del server (default: libera)")
    args = parser.parse_args()

    os.chdir(ROOT)
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    _configure_logging()

    from app.server import AppContext, create_server

    ctx = AppContext(paper=args.paper)
    server = create_server(ctx, args.port)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    logging.getLogger("app").info("App avviata su %s", url)

    try:
        if args.no_window:
            print(f"App pronta: {url}  (Ctrl+C per chiudere)", flush=True)
            server.serve_forever()
        else:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            if not _open_window(url):
                webbrowser.open(url)
                print(f"App pronta: {url}  (Ctrl+C per chiudere)", flush=True)
                threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        ctx.backtests.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
