"""
Suite del bot. Esecuzione dalla root del progetto:

    .venv\\Scripts\\python.exe -m unittest discover -s tests -t .

MT5 è simulato: i test non toccano il terminale. Log e DB sono reindirizzati
a una cartella temporanea prima che i moduli del bot vengano importati.
"""

import os
import tempfile

import config

_tmp = tempfile.mkdtemp(prefix="final_bot_tests_")
config.LOG_FILE = os.path.join(_tmp, "bot.log")
config.DB_PATH = os.path.join(_tmp, "trades.db")
config.LOG_LEVEL = "CRITICAL"

# I test del simulatore partono da un bot sempre acceso; l'orario ha i suoi test
config.BT_OPERATING_HOURS = None

# Nessun avviso vero durante i test, anche con Telegram configurato sul PC
config.ALERT_LOG_FILE = os.path.join(_tmp, "alerts.log")
os.environ.pop("BOT_TELEGRAM_TOKEN", None)
os.environ.pop("BOT_TELEGRAM_CHAT_ID", None)
