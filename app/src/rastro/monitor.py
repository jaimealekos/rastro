"""Bucle de fondo: lee los artículos vencidos, aplica retroceso y avisa."""

import asyncio
import logging
import random
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from rastro._vendor.webstalker import schedule
from rastro._vendor.webstalker.quiet_hours import QuietHours
from rastro._vendor.notificaciones import Notifier
from rastro.alerts import (
    compose_alert,
    compose_auction_alert,
    evaluate,
    price_changed,
)
from rastro.config import Config
from rastro.db import (
    SETTING_DEFAULT_REFRESH_HOURS,
    SETTING_HEARTBEAT_AT,
    Database,
    Item,
    StoreState,
)
from rastro.egress import Route, state_key
from rastro.fetcher import AuthMissing, NetworkError, Reader
from rastro.guard import StoreGuard, scheduling_quiet
from rastro.searchwatch import SearchWatcher
from rastro.stores import get_store
from rastro.stores.base import (
    Blocked,
    ParseError,
    ProductNotFound,
    Snapshot,
    Store,
    format_eur,
)

_log = logging.getLogger(__name__)

# Una hora tras el fin de subasta, para leer el precio final; nunca más tarde.
_AUCTION_TRAILING_DELAY = timedelta(hours=1)


def utc_now() -> datetime:
    """Hora actual en UTC."""
    return datetime.now(timezone.utc)


def _alert_names(item: Item, snapshot: Snapshot) -> tuple[str, str | None]:
    """Nombre a mostrar en el correo y el título de tienda a añadir si hay alias."""
    if item.has_alias:
        return item.alias, snapshot.title
    return snapshot.title, None


class Monitor:
    """Pasa los artículos vencidos de uno en uno y deja latido en cada pasada."""

    def __init__(
        self,
        db: Database,
        config: Config,
        reader: Reader,
        notifier: Notifier,
        clock: Callable[[], datetime] = utc_now,
        rng: random.Random | None = None,
        *,
        guard: StoreGuard | None = None,
        watcher: SearchWatcher | None = None,
    ) -> None:
        self._db = db
        self._config = config
        self._reader = reader
        self._notifier = notifier
        self._clock = clock
        self._rng = rng if rng is not None else random.Random()
        self._tz = ZoneInfo(config.timezone)
        self._quiet = QuietHours.parse(config.quiet_hours)
        self._schedule_quiet = scheduling_quiet(config)
        self._guard = (
            guard
            if guard is not None
            else StoreGuard(db, config, reader, clock, self._rng, self._tz, self._event)
        )
        self._watcher = watcher
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake_event: asyncio.Event | None = None

    @property
    def guard(self) -> StoreGuard:
        """Guardia de tiendas compartida con el vigilante de búsquedas."""
        return self._guard

    async def run_forever(self) -> None:
        """Bucle infinito de pasadas; `wake()` adelanta la siguiente espera."""
        self._loop = asyncio.get_running_loop()
        event = asyncio.Event()
        self._wake_event = event
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - el bucle nunca debe morir
                _log.exception("Fallo en la pasada del monitor")
                try:
                    self._event(
                        "error",
                        f"Fallo en la pasada del monitor: {exc!r}",
                        self._clock(),
                    )
                except Exception:  # noqa: BLE001 - un evento roto no para el bucle
                    _log.exception("No se pudo registrar el fallo de la pasada del monitor")
            if self._watcher is not None:
                try:
                    await self._watcher.tick()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - el bucle nunca debe morir
                    _log.exception("Fallo en la pasada de búsquedas")
                    try:
                        self._event(
                            "error",
                            f"Fallo en la pasada de búsquedas: {exc!r}",
                            self._clock(),
                        )
                    except Exception:  # noqa: BLE001 - un evento roto no para el bucle
                        _log.exception(
                            "No se pudo registrar el fallo de la pasada de búsquedas"
                        )
            try:
                await asyncio.wait_for(
                    event.wait(), self._config.loop_interval_seconds
                )
            except TimeoutError:
                pass
            event.clear()

    async def tick(self) -> int:
        """Una pasada; devuelve cuántos artículos intentó leer."""
        now = self._clock()
        self._db.set_setting(SETTING_HEARTBEAT_AT, now.isoformat())
        await self._send_auction_alerts(now)
        if self._quiet is not None and self._quiet.contains(now.astimezone(self._tz)):
            return 0
        attempts = 0
        for item in self._db.due_items(now):
            if self._guard.in_cooldown(item.store_id, now) or self._guard.waking(
                item.store_id, now
            ):
                continue
            try:
                attempts += await self._process_item(item, now)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - un artículo roto no para la pasada
                t = self._clock()
                current = self._db.get_item(item.id)
                if current is None:
                    continue
                attempts += 1
                _log.exception("Error inesperado tratando la lectura de %s", item.url)
                message = f"Error inesperado: {exc!r}"
                self._db.record_item_error(
                    current.id, message, self.next_check_for(current, t)
                )
                self._event(
                    "error",
                    message,
                    t,
                    store_id=current.store_id,
                    item_id=current.id,
                )
        return attempts

    async def _process_item(self, item: Item, now: datetime) -> int:
        """Lee y trata un artículo; devuelve 1 si intentó leerlo, 0 si no."""
        try:
            store = get_store(item.store_id)
        except KeyError:
            t = self._clock()
            current = self._db.get_item(item.id)
            if current is None:
                return 0
            message = f"Tienda desconocida: {item.store_id}"
            self._db.record_item_error(
                current.id, message, self.next_check_for(current, t)
            )
            self._event(
                "error", message, t, store_id=item.store_id, item_id=current.id
            )
            return 0

        picked = self._guard.pick_route(store.id, now)
        if picked is None:
            return 0
        route, route_state = picked

        try:
            snapshot = await asyncio.to_thread(
                self._reader.read, store, item.url, route.name
            )
        except Blocked as exc:
            t = self._clock()
            # La tienda se pausa aunque el artículo se haya borrado durante la lectura.
            current = self._db.get_item(item.id)
            cooldown_end = self._guard.handle_blocked(
                store.name,
                store.id,
                route,
                exc,
                t,
                interval=self._refresh_interval(current or item),
            )
            if current is not None:
                self._db.postpone_item(current.id, cooldown_end)
            return 1
        except ProductNotFound as exc:
            t = self._clock()
            current = self._db.get_item(item.id)
            if current is None:
                return 1
            self._record_error(current, str(exc), t, level="warning")
            return 1
        except ParseError as exc:
            t = self._clock()
            current = self._db.get_item(item.id)
            if current is None:
                return 1
            self._db.set_store_error(state_key(store.id, route.name), str(exc))
            self._record_error(current, str(exc), t, level="error")
            return 1
        except AuthMissing as exc:
            t = self._clock()
            current = self._db.get_item(item.id)
            if current is None:
                return 1
            self._db.set_store_error(state_key(store.id, route.name), str(exc))
            self._record_error(current, str(exc), t, level="error")
            return 1
        except NetworkError as exc:
            t = self._clock()
            current = self._db.get_item(item.id)
            if current is None:
                return 1
            self._db.record_item_error(
                current.id,
                str(exc),
                t + timedelta(minutes=self._config.network_retry_minutes),
            )
            if str(exc) != current.last_error:
                self._event(
                    "warning", str(exc), t, store_id=store.id, item_id=current.id
                )
            return 1

        t = self._clock()
        current = self._db.get_item(item.id)
        if current is None:
            return 1
        await self._handle_snapshot(current, store, route, route_state, snapshot, t)
        return 1

    def wake(self) -> None:
        """Despierta el bucle de inmediato; seguro desde cualquier hilo."""
        loop = self._loop
        event = self._wake_event
        if loop is None or event is None:
            return
        loop.call_soon_threadsafe(event.set)

    def next_check_for(self, item: Item, now: datetime) -> datetime:
        """Siguiente comprobación con el intervalo del artículo y azar hacia abajo.

        Nunca supera `now + intervalo`; si cae en la franja de silencio se adelanta
        al azar dentro de los `quiet_advance_minutes` previos a su inicio.
        """
        interval = self._refresh_interval(item)
        target = schedule.next_run_at(
            now.astimezone(self._tz),
            interval,
            jitter_ratio=self._config.refresh_jitter_ratio,
            symmetric=False,
            rand=self._rng.random,
            quiet=self._schedule_quiet,
            advance_spread=timedelta(minutes=self._config.quiet_advance_minutes),
        )
        limit = now.astimezone(timezone.utc) + interval
        if target.astimezone(timezone.utc) > limit:
            target = limit.astimezone(self._tz)
        return self._shorten_for_auction(item, now, target)

    def _refresh_interval(self, item: Item) -> timedelta:
        """Intervalo de refresco del artículo: el suyo o el valor por defecto."""
        hours = item.refresh_hours
        if hours is None:
            setting = self._db.get_setting(SETTING_DEFAULT_REFRESH_HOURS)
            hours = (
                int(setting)
                if setting is not None
                else self._config.default_refresh_hours
            )
        return timedelta(hours=hours)

    @staticmethod
    def _shorten_for_auction(
        item: Item, now: datetime, target: datetime
    ) -> datetime:
        """Como mucho `fin de subasta + 1 h`, para leer el precio final; nunca más tarde."""
        ends_at = item.auction_ends_at
        if ends_at is None:
            return target
        auction_target = ends_at + _AUCTION_TRAILING_DELAY
        if auction_target > now and auction_target < target:
            return auction_target
        return target

    def handle_blocked(
        self, store: Store, route: Route, error: Blocked, at: datetime
    ) -> None:
        """Pausa esa tienda por esa ruta; delega en la guardia compartida."""
        self._guard.handle_blocked(store.name, store.id, route, error, at)

    async def _handle_snapshot(
        self,
        item: Item,
        store: Store,
        route: Route,
        route_state: StoreState,
        snapshot: Snapshot,
        t: datetime,
    ) -> None:
        """Guarda la lectura buena, registra transiciones y dispara alertas."""
        reading_item = replace(item, auction_ends_at=snapshot.auction_ends_at)
        self._db.record_reading(
            item.id,
            t,
            snapshot.price_cents,
            snapshot.available,
            snapshot.title,
            snapshot.image_url,
            self.next_check_for(reading_item, t),
        )
        self._db.set_item_auction(item.id, snapshot.auction_ends_at)
        self._guard.mark_ok(store.name, store.id, route, route_state, t)

        if (
            item.last_price_cents is not None
            and snapshot.price_cents is not None
            and snapshot.price_cents != item.last_price_cents
        ):
            self._event(
                "info",
                f"{item.display_name}: {format_eur(item.last_price_cents)}"
                f" → {format_eur(snapshot.price_cents)}",
                t,
                store_id=store.id,
                item_id=item.id,
            )
        stock_changed = (
            item.last_available is not None
            and snapshot.available != item.last_available
        )
        if stock_changed:
            change = "vuelve a haber stock" if snapshot.available else "sin stock"
            self._event(
                "info",
                f"{item.display_name}: {change}",
                t,
                store_id=store.id,
                item_id=item.id,
            )
        if item.last_error:
            self._event(
                "info",
                f"{item.display_name}: vuelve a leerse bien",
                t,
                store_id=store.id,
                item_id=item.id,
            )

        await self._send_alerts(item, store, snapshot, t)

    async def _send_alerts(
        self, item: Item, store: Store, snapshot: Snapshot, t: datetime
    ) -> None:
        """Decide y encola los avisos de alerta de una lectura buena."""
        decision = evaluate(
            snapshot.price_cents,
            item.alert_below_cents,
            item.alert_above_cents,
            item.alert_below_fired,
            item.alert_above_fired,
        )
        below_fired, above_fired = decision.below_fired, decision.above_fired
        for kind, threshold, fire in (
            ("below", item.alert_below_cents, decision.fire_below),
            ("above", item.alert_above_cents, decision.fire_above),
            (
                "change",
                None,
                item.alert_any_change
                and price_changed(item.last_price_cents, snapshot.price_cents),
            ),
        ):
            if not fire:
                continue
            display_name, product_title = _alert_names(item, snapshot)
            title, body = compose_alert(
                kind,
                display_name,
                store.name,
                item.url,
                snapshot.price_cents,
                threshold,
                item.last_price_cents,
                product_title,
            )
            if self._notify(item, title, body, level="normal", kind="price"):
                continue
            # Sin marcar: ese umbral vuelve a dispararse en la próxima lectura.
            if kind == "below":
                below_fired = item.alert_below_fired
            elif kind == "above":
                above_fired = item.alert_above_fired
        self._db.set_alert_fired(item.id, below=below_fired, above=above_fired)

    async def _send_auction_alerts(self, now: datetime) -> None:
        """Avisa del fin de subasta de los artículos que entran en plazo, sin pedir a la tienda."""
        lead = timedelta(minutes=self._config.auction_alert_lead_minutes)
        for item in self._db.list_items():
            ends_at = item.auction_ends_at
            if ends_at is None or item.auction_alert_sent:
                continue
            if ends_at <= now:
                # El programa estaba parado: el fin ya pasó; se marca sin avisar.
                self._db.mark_auction_alert_sent(item.id)
                continue
            if now < ends_at - lead:
                continue
            title, body = compose_auction_alert(
                item, ends_at, item.last_price_cents, self._tz
            )
            if self._notify(
                item,
                title,
                body,
                level="urgent",
                kind="auction",
                dedupe_key=f"auction:{item.url}:{ends_at.isoformat()}",
                expires_at=ends_at,
            ):
                self._db.mark_auction_alert_sent(item.id)

    def _notify(self, item: Item, title: str, body: str, **options) -> bool:
        """Crea el aviso de un artículo; False si no se pudo, sin parar la pasada.

        También es True si ya existía otro con la misma clave (`notify` devuelve None), y
        False, sin crearlo, si falló el paso de la cuenta antigua y aún no hay otra vía.
        """
        if self._db.mail_migration_pending() and not self._notifier.is_active():
            return False
        try:
            self._notifier.notify(title, body, url=item.url, **options)
        except Exception:  # noqa: BLE001 - un aviso roto no puede dejar sin leer precios
            _log.exception("No se pudo crear el aviso de %s", item.url)
            return False
        return True

    def _record_error(
        self, item: Item, message: str, at: datetime, level: str
    ) -> None:
        """Guarda un error de artículo y solo avisa si el mensaje es nuevo."""
        self._db.record_item_error(item.id, message, self.next_check_for(item, at))
        if message != item.last_error:
            self._event(level, message, at, store_id=item.store_id, item_id=item.id)

    def _event(
        self,
        level: str,
        message: str,
        at: datetime,
        store_id: str | None = None,
        item_id: int | None = None,
    ) -> None:
        self._db.add_event(
            level, message, at, store_id=store_id, item_id=item_id
        )
