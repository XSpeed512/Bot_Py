"""
strategy/sessions.py
====================
Sessioni di mercato: 08:00-17:00 locali di ogni piazza, con l'ora legale gestita
dal fuso IANA. In UTC la finestra di Londra e New York si sposta di un'ora durante
l'anno, e in date diverse tra Europa e Stati Uniti.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

_OPEN_HOUR = 8
_CLOSE_HOUR = 17

_SESSION_ZONES = {
    "london":   ZoneInfo("Europe/London"),
    "new_york": ZoneInfo("America/New_York"),
    "asian":    ZoneInfo("Asia/Tokyo"),
}


def in_session(current_time: datetime, session: str) -> bool:
    """current_time deve avere un fuso. Una sessione sconosciuta non è mai aperta."""
    zone = _SESSION_ZONES.get(session)
    if zone is None:
        return False
    return _OPEN_HOUR <= current_time.astimezone(zone).hour < _CLOSE_HOUR


def session_allowed(current_time: datetime, allowed: list[str]) -> bool:
    """True se è aperta almeno una delle sessioni. Una lista vuota non filtra."""
    return not allowed or any(in_session(current_time, name) for name in allowed)
