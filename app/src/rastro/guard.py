"""Guardia compartida de rutas, retroceso y pausa cruzada por tienda.

La usan tanto la vigilancia de precios como la de búsquedas: un captcha de una tienda
pausa las dos cosas, porque el estado de bloqueo es el mismo por tienda y ruta.
"""

from collections.abc import Callable
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from rastro._vendor.webstalker import backoff, classify
from rastro._vendor.webstalker.quiet_hours import QuietHours
from rastro.config import Config
from rastro.db import SETTING_DEFAULT_REFRESH_HOURS, Database, StoreState
from rastro.egress import Route, routes_from, state_key
from rastro.stores.base import Blocked


def scheduling_quiet(config: Config) -> QuietHours | None:
    """Franja con la que se programan las lecturas: la de silencio ampliada por el final.

    Una lectura que caería durante el escalonado de salida (`quiet_wake_spread_minutes`)
    se adelanta antes del silencio en vez de retrasarse. Sin escalonado, o si la franja
    ampliada ocuparía el día entero, se usa la franja normal.
    """
    quiet = QuietHours.parse(config.quiet_hours)
    spread = config.quiet_wake_spread_minutes
    if quiet is None or spread == 0:
        return quiet
    start = datetime.combine(date.min, quiet.start)
    end = datetime.combine(date.min, quiet.end)
    length = (end - start) % timedelta(days=1)
    if length + timedelta(minutes=spread) >= timedelta(days=1):
        return quiet
    return QuietHours(quiet.start, (start + length + timedelta(minutes=spread)).time())


class StoreGuard:
    """Elige ruta libre, aplica el retroceso y mantiene la pausa cruzada de la tienda."""

    def __init__(
        self,
        db: Database,
        config: Config,
        reader,
        clock: Callable[[], datetime],
        rng,
        tz: ZoneInfo,
        event: Callable[..., None],
        routes: Callable[[], tuple[Route, ...]] | None = None,
    ) -> None:
        self._db = db
        self._config = config
        self._reader = reader
        self._clock = clock
        self._rng = rng
        self._tz = tz
        self._event = event
        self._routes = routes if routes is not None else (lambda: routes_from(config))
        # Pausa cruzada de la tienda tras un bloqueo, para no caer por otra ruta.
        self._store_cooldown: dict[str, datetime] = {}
        # Descanso de una ruta que vuelve a responder tras un bloqueo, por clave de estado.
        self._route_rest: dict[str, datetime] = {}
        self._quiet = QuietHours.parse(config.quiet_hours)
        # Hora de despertar de cada (tienda, fin de silencio), sorteada una sola vez.
        self._wake_at: dict[tuple[str, datetime], datetime] = {}
        self._backoff_policy = backoff.BackoffPolicy(
            steps=tuple(timedelta(minutes=m) for m in config.backoff_minutes),
            jitter_ratio=config.backoff_jitter_ratio,
            reset_on_success=False,
            memory=timedelta(hours=config.backoff_memory_hours),
        )

    def pick_route(
        self, store_id: str, now: datetime
    ) -> tuple[Route, StoreState] | None:
        """Ruta libre al azar entre las no pausadas y sin hueco pendiente."""
        candidates: list[tuple[Route, StoreState]] = []
        for route in self._routes():
            key = state_key(store_id, route.name)
            state = self._db.get_store_state(key)
            if state.blocked_until is not None and state.blocked_until > now:
                continue
            rest = self._route_rest.get(key)
            if rest is not None and rest > now:
                continue
            if self._reader.wait_time(store_id, route.name) == 0:
                candidates.append((route, state))
        if not candidates:
            return None
        return self._rng.choice(candidates)

    def in_cooldown(self, store_id: str, now: datetime) -> bool:
        """True si la tienda sigue en la pausa cruzada de un bloqueo reciente."""
        cooldown = self._store_cooldown.get(store_id)
        return cooldown is not None and cooldown > now

    def waking(self, store_id: str, now: datetime) -> bool:
        """True si la tienda aún está en su escalonado tras acabar el silencio."""
        if self._quiet is None:
            return False
        local_now = now.astimezone(self._tz)
        if self._quiet.contains(local_now):
            return False
        end = self._quiet.end_before(local_now)
        wake = self._wake_at.get((store_id, end))
        if wake is None:
            self._wake_at = {k: v for k, v in self._wake_at.items() if k[1] >= end}
            spread = self._config.quiet_wake_spread_minutes
            wake = end + timedelta(minutes=self._rng.random() * spread)
            self._wake_at[(store_id, end)] = wake
        return local_now < wake

    def handle_blocked(
        self,
        store_name: str,
        store_id: str,
        route: Route,
        error: Blocked,
        at: datetime,
        *,
        interval: timedelta | None = None,
    ) -> datetime:
        """Pausa esa tienda por esa ruta; devuelve el fin de la pausa cruzada.

        `interval` es el intervalo del llamador (la búsqueda o el artículo que se
        bloqueó): la pausa nunca lo supera. Sin él, se usa el de precios.
        """
        delay = interval if interval is not None else self._default_interval()
        key = state_key(store_id, route.name)
        state = backoff.register_block(
            self._backoff_state(self._db.get_store_state(key)),
            self._backoff_policy,
            at,
            rand=self._rng.random,
            min_delay=classify.parse_retry_after(error.retry_after, at),
        )
        blocked_until = min(state.blocked_until, at + delay)
        self._db.set_store_blocked(key, state.level, blocked_until, str(error), at)
        local_at = at.astimezone(self._tz)
        local_until = blocked_until.astimezone(self._tz)
        if local_until.date() == local_at.date():
            hora = f"{local_until:%H:%M}"
        else:
            hora = f"{local_until:%d/%m %H:%M}"
        self._event(
            "warning",
            f"{store_name} ({route.name}) en pausa hasta {hora} "
            f"(escalón {state.level}): {error}",
            at,
            store_id=store_id,
        )
        cooldown = at + timedelta(
            minutes=self._config.block_cooldown_minutes
            + self._rng.random() * self._config.block_cooldown_jitter_minutes
        )
        cooldown_end = min(cooldown, at + delay)
        self._store_cooldown[store_id] = cooldown_end
        return cooldown_end

    def mark_ok(
        self,
        store_name: str,
        store_id: str,
        route: Route,
        route_state: StoreState,
        at: datetime,
    ) -> None:
        """Un acierto: avisa si venía de bloqueo o error y levanta la pausa de la ruta."""
        key = state_key(store_id, route.name)
        if route_state.blocked_until is not None:
            rest = timedelta(
                minutes=self._config.recovery_rest_minutes
                + self._rng.random() * self._config.recovery_rest_jitter_minutes
            )
            self._route_rest[key] = at + min(rest, self._default_interval())
        if route_state.blocked_until is not None or route_state.last_error:
            self._event(
                "info",
                f"{store_name} ({route.name}) vuelve a responder",
                at,
                store_id=store_id,
            )
        self._db.set_store_ok(key, at)

    def _default_interval(self) -> timedelta:
        setting = self._db.get_setting(SETTING_DEFAULT_REFRESH_HOURS)
        hours = (
            int(setting) if setting is not None else self._config.default_refresh_hours
        )
        return timedelta(hours=hours)

    def _backoff_state(self, state: StoreState) -> backoff.BackoffState:
        """Traduce el estado guardado al de la librería, con su memoria."""
        return backoff.BackoffState(
            level=state.backoff_step,
            blocked_until=state.blocked_until,
            last_block_at=state.last_block_at,
        )
