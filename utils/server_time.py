"""
utils/server_time.py
====================
Conversione tra l'ora del server MT5 e UTC, condivisa da bot e backtest.

Il server ha l'orario di New York spostato di 7 ore: UTC+2 d'inverno, UTC+3 con
l'ora legale USA. Con la stessa regola bot e backtest vedono la stessa ora.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

_NEW_YORK = ZoneInfo("America/New_York")
_SERVER_MINUS_NEW_YORK = timedelta(hours=7)


def server_to_utc(server_seconds: int) -> datetime:
    """Ora del server MT5 (secondi, come nelle barre) → UTC."""
    wall = datetime.fromtimestamp(server_seconds, tz=timezone.utc).replace(tzinfo=None)
    new_york = (wall - _SERVER_MINUS_NEW_YORK).replace(tzinfo=_NEW_YORK)
    return new_york.astimezone(timezone.utc)


def utc_to_server(moment: datetime) -> int:
    """Operazione inversa di server_to_utc."""
    new_york = moment.astimezone(_NEW_YORK).replace(tzinfo=None)
    wall = new_york + _SERVER_MINUS_NEW_YORK
    return int(wall.replace(tzinfo=timezone.utc).timestamp())
