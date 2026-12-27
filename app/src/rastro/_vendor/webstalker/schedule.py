"""Próxima ejecución de un trabajo periódico y detección de latido caducado.

Ver docs/modulos/schedule.md. Sin red y sin dependencias: el instante (`now`), el
azar (`rand`) y el retroceso (`blocked_until`) entran inyectados. El silencio se
evalúa sobre la hora de pared de `target`, así que `now` debe venir en la zona
local de quien llama.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta

from .clock import after, elapsed
from .jitter import Rand, _draw, jitter_down, jitter_symmetric
from .quiet_hours import QuietHours


def _check_aware(moment: datetime, name: str = "now") -> None:
    if moment.tzinfo is None:
        raise ValueError(f"{name} debe llevar zona horaria (tzinfo)")


def next_run_at(
    now: datetime,
    interval: timedelta,
    *,
    jitter_ratio: float = 0.0,
    symmetric: bool = False,
    rand: Rand = random.random,
    quiet: QuietHours | None = None,
    blocked_until: datetime | None = None,
    advance_spread: timedelta | None = None,
) -> datetime:
    """Instante en que debe volver a correr un trabajo periódico.

    El retroceso manda sobre el intervalo: si `blocked_until` sigue en el futuro,
    vence tal cual y no se sortea ni se aplica el silencio. Sin retroceso se
    aplica el jitter (hacia abajo por defecto) y, si hay `quiet`, se pospone al
    fin de la franja. Con `advance_spread` el trabajo se adelanta al azar dentro
    de `[start - advance_spread, start)` en vez de posponerse, salvo que `now` ya
    esté en ese margen o en la propia franja: el adelanto ya se gastó y repetirlo
    encadenaría ejecuciones hasta el inicio del silencio, así que se pospone.
    """
    _check_aware(now)
    if blocked_until is not None:
        _check_aware(blocked_until, "blocked_until")
        if elapsed(now, blocked_until) > timedelta(0):
            return blocked_until
    if advance_spread is not None and advance_spread < timedelta(0):
        raise ValueError(
            f"advance_spread fuera de rango: {advance_spread}; admite >= 0"
        )
    step = (
        jitter_symmetric(interval, jitter_ratio, rand)
        if symmetric
        else jitter_down(interval, jitter_ratio, rand)
    )
    target = after(now, step)
    if quiet is not None and quiet.contains(target):
        # Si la hora de inicio se repite por el cambio de hora, vale la primera.
        start = quiet.start_before(target).replace(fold=0)
        if advance_spread is None or elapsed(now, start) <= advance_spread:
            return quiet.postpone(target)
        # Con rand()==0 el candidato caería justo en `start`, que ya está dentro
        # de la franja: como muy tarde, un segundo antes.
        target = after(start, -max(advance_spread * _draw(rand), timedelta(seconds=1)))
        # Un inicio que no existe esa noche (salto de primavera) deja el
        # candidato dentro de la franja: se pospone.
        target = quiet.postpone(target)
    return target


def is_stale(
    last_beat: datetime | None,
    now: datetime,
    interval: timedelta,
    grace_factor: float = 2.0,
) -> bool:
    """¿Está caducado el latido? Sin latido o con retraso mayor que la tolerancia."""
    _check_aware(now)
    if interval <= timedelta(0):
        raise ValueError(f"intervalo fuera de rango: {interval}; admite > 0")
    if grace_factor <= 0:
        raise ValueError(f"grace_factor fuera de rango: {grace_factor}; admite > 0")
    if last_beat is None:
        return True
    _check_aware(last_beat, "last_beat")
    return elapsed(last_beat, now) > interval * grace_factor
