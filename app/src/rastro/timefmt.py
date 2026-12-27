"""Convierte fechas UTC a hora local y las escribe en castellano abreviado."""

import math
from datetime import datetime
from zoneinfo import ZoneInfo

MONTHS = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")

_MINUTE = 60
_HOUR = 60 * 60
_DAY = 24 * 60 * 60
_LONG_AGO = 48 * _HOUR


def _require_aware(dt: datetime) -> None:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"Fecha sin zona horaria: {dt}")


def local(dt: datetime, tz: ZoneInfo) -> datetime:
    """Convierte una fecha con zona a la zona indicada."""
    _require_aware(dt)
    return dt.astimezone(tz)


def _month(dt: datetime) -> str:
    return MONTHS[dt.month - 1]


def day_month(dt: datetime, tz: ZoneInfo) -> str:
    """«3 mar»."""
    d = local(dt, tz)
    return f"{d.day} {_month(d)}"


def day_month_short_year(dt: datetime, tz: ZoneInfo) -> str:
    """«3 mar 25»."""
    d = local(dt, tz)
    return f"{d.day} {_month(d)} {d.year % 100:02d}"


def day_month_year(dt: datetime, tz: ZoneInfo) -> str:
    """«3 mar 2026»."""
    d = local(dt, tz)
    return f"{d.day} {_month(d)} {d.year}"


def day_month_time(dt: datetime, tz: ZoneInfo) -> str:
    """«30 sep 14:05»."""
    d = local(dt, tz)
    return f"{d.day} {_month(d)} {d:%H:%M}"


def date_time(dt: datetime, tz: ZoneInfo) -> str:
    """«30 sep 2026, 14:05»."""
    d = local(dt, tz)
    return f"{d.day} {_month(d)} {d.year}, {d:%H:%M}"


def hour_minute(dt: datetime, tz: ZoneInfo) -> str:
    """«14:05»."""
    return local(dt, tz).strftime("%H:%M")


def hour_minute_second(dt: datetime, tz: ZoneInfo) -> str:
    """«14:05:12»."""
    return local(dt, tz).strftime("%H:%M:%S")


def relative_past(dt: datetime, now: datetime) -> str:
    """Tiempo transcurrido hasta `now`, con unidades abreviadas."""
    _require_aware(dt)
    _require_aware(now)
    seconds = (now - dt).total_seconds()
    if seconds < _MINUTE:
        return "ahora mismo"
    if seconds < _HOUR:
        return f"hace {int(seconds // _MINUTE)} min"
    if seconds < _LONG_AGO:
        return f"hace {int(seconds // _HOUR)} h"
    return f"hace {int(seconds // _DAY)} días"


def relative_future(dt: datetime, now: datetime) -> str:
    """Tiempo que falta hasta `dt` desde `now`, sin prometer antes de tiempo."""
    _require_aware(dt)
    _require_aware(now)
    seconds = (dt - now).total_seconds()
    if seconds <= 0:
        return "ahora"
    if seconds < _MINUTE:
        return "en menos de 1 min"
    if seconds < _HOUR:
        return f"en {math.ceil(seconds / _MINUTE)} min"
    if seconds < _LONG_AGO:
        return f"en {math.ceil(seconds / _HOUR)} h"
    return f"en {math.ceil(seconds / _DAY)} días"
