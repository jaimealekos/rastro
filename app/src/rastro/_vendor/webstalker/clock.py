"""Aritmética de tiempo transcurrido sobre instantes con zona horaria.

Ver docs/modulos/clock.md. Python suma, resta y compara dos `datetime` de la misma zona por su
hora de pared: en los cambios de hora se equivoca hasta una hora. Aquí se opera
siempre en UTC. Sin red y sin dependencias.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta


def _utc(moment: datetime) -> datetime:
    """`moment` en UTC; sin zona, `astimezone` lo tomaría por hora local en silencio."""
    if moment.tzinfo is None:
        raise ValueError(f"el instante {moment} debe llevar zona horaria (tzinfo)")
    return moment.astimezone(UTC)


def after(moment: datetime, delta: timedelta) -> datetime:
    """Instante en que habrá pasado `delta` desde `moment`, en la zona de `moment`."""
    return (_utc(moment) + delta).astimezone(moment.tzinfo)


def elapsed(since: datetime, until: datetime) -> timedelta:
    """Tiempo transcurrido de `since` a `until`; negativo si `until` es anterior."""
    return _utc(until) - _utc(since)
