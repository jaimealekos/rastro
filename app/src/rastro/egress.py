"""Rutas de salida a internet y vista combinada de su estado por tienda."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from rastro.config import Config
from rastro.db import StoreState

DIRECT = "directa"


@dataclass(frozen=True)
class Route:
    """Una salida a internet: la directa (sin proxy) o un proxy con nombre."""

    name: str
    proxy: str | None          # None solo para DIRECT


def routes_from(config: Config) -> tuple[Route, ...]:
    """La ruta directa y una por proxy, ordenadas por nombre."""
    proxies = tuple(
        Route(name, config.proxies[name]) for name in sorted(config.proxies)
    )
    return (Route(DIRECT, None),) + proxies


def state_key(store_id: str, route_name: str) -> str:
    """Clave del estado de una tienda por ruta; la directa conserva el id a secas."""
    return store_id if route_name == DIRECT else f"{store_id}@{route_name}"


def merged_state(
    store_id: str, states: Sequence[StoreState], now: datetime
) -> StoreState:
    """Vista de la tienda para el portal a partir de los estados de sus rutas.

    La tienda está en pausa solo si TODAS sus rutas lo están (`blocked_until > now`).
    """
    if not states:
        raise ValueError("merged_state necesita al menos un estado de ruta")
    paused = [
        state
        for state in states
        if state.blocked_until is not None and state.blocked_until > now
    ]
    latest_ok = max(
        (state.last_ok_at for state in states if state.last_ok_at is not None),
        default=None,
    )
    latest_block = max(
        (state.last_block_at for state in states if state.last_block_at is not None),
        default=None,
    )
    if len(paused) < len(states):
        first_error = next(
            (state.last_error for state in states if state.last_error is not None),
            None,
        )
        return StoreState(store_id, 0, None, latest_ok, first_error, latest_block)
    earliest = min(paused, key=lambda state: state.blocked_until)  # type: ignore[arg-type,return-value]
    return StoreState(
        store_id=store_id,
        backoff_step=max(state.backoff_step for state in paused),
        blocked_until=earliest.blocked_until,
        last_ok_at=latest_ok,
        last_error=earliest.last_error,
        last_block_at=latest_block,
    )
