"""Pasadas de las búsquedas guardadas y avisos por correo de los resultados nuevos."""

import asyncio
import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from rastro._vendor.webstalker import schedule
from rastro._vendor.webstalker.quiet_hours import QuietHours
from rastro._vendor.notificaciones import Notifier
from rastro.config import HHMM_RE, Config
from rastro.db import Database, Search, SearchResult, widens_price_range
from rastro.egress import state_key
from rastro.fetcher import AuthMissing, NetworkError, Reader
from rastro.guard import StoreGuard, scheduling_quiet
from rastro.searchmail import (
    compose_empty_alert,
    compose_results_notification,
    notification_data,
)
from rastro.searches import get_source
from rastro.searches.base import (
    SearchPage,
    SearchQuery,
    normalize_title,
    parse_excluded_words,
    price_in_range,
    title_has_excluded,
)
from rastro.stores.base import Blocked, ParseError

_log = logging.getLogger(__name__)

# Claves de la tabla `settings`.
SETTING_SEARCH_NOTIFY_MODE = "search_notify_mode"
SETTING_SEARCH_DIGEST_HOUR = "search_digest_hour"

NOTIFY_PER_PASS = "per_pass"
NOTIFY_DAILY = "daily"
DEFAULT_NOTIFY_MODE = NOTIFY_DAILY

_MAX_INCOMPLETE_BEFORE_BASELINE = 3
_WALLAPOP_SOURCE_ID = "wallapop"
_SECONDS_PER_DAY = 86_400


def _restarts_baseline(before: Search, after: Search) -> bool:
    """True si la edición cambia lo que se pide a la tienda y exige otro punto de partida."""
    return (
        before.query_text != after.query_text
        or before.category != after.category
        or widens_price_range(
            before.min_price_cents,
            before.max_price_cents,
            after.min_price_cents,
            after.max_price_cents,
        )
    )


def normalize_notify_mode(value: str | None) -> str:
    """Modo de aviso válido; ausente o desconocido cae al de por defecto."""
    return value if value in (NOTIFY_PER_PASS, NOTIFY_DAILY) else DEFAULT_NOTIFY_MODE


def effective_digest_hour(db: Database, config: Config) -> str:
    """Hora del resumen diario: el ajuste si es HH:MM válido y, si no, la del TOML."""
    value = db.get_setting(SETTING_SEARCH_DIGEST_HOUR)
    if value is not None and HHMM_RE.match(value):
        return value
    return config.search_digest_hour



@dataclass(frozen=True)
class _SearchError:
    """Un fallo al pedir una página, con lo necesario para registrar y aplazar."""

    kind: str
    message: str
    at: datetime
    cooldown_end: datetime | None = None


class SearchWatcher:
    """Pasa las búsquedas vencidas, guarda los resultados nuevos y avisa."""

    def __init__(
        self,
        db: Database,
        config: Config,
        reader: Reader,
        guard: StoreGuard,
        notifier: Notifier,
        clock: Callable[[], datetime],
        rng,
        tz: ZoneInfo,
    ) -> None:
        self._db = db
        self._config = config
        self._reader = reader
        self._guard = guard
        self._notifier = notifier
        self._clock = clock
        self._rng = rng
        self._tz = tz
        self._quiet = QuietHours.parse(config.quiet_hours)
        self._schedule_quiet = scheduling_quiet(config)
        self._empty_alert_warned: set[int] = set()

    @property
    def guard(self) -> StoreGuard:
        """Guardia de tiendas compartida con el monitor de precios."""
        return self._guard

    async def tick(self) -> int:
        """Una pasada; devuelve cuántas peticiones se hicieron.

        En la franja de silencio no se piden páginas, pero el resumen diario sí sale.
        """
        now = self._clock()
        requests = 0
        quiet = self._quiet is not None and self._quiet.contains(now.astimezone(self._tz))
        if not quiet:
            for search in self._db.due_searches(now):
                try:
                    requests += await self._check_search(search, now)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - una búsqueda rota no para la pasada
                    t = self._clock()
                    current = self._db.get_search(search.id)
                    if current is None:
                        continue
                    _log.exception(
                        "Error inesperado en la búsqueda %r", search.query_text
                    )
                    message = f"Error inesperado: {exc!r}"
                    self._db.record_search_error(
                        current.id, message, self.next_check_for(current, t)
                    )
                    self._event(
                        "error",
                        message,
                        t,
                        store_id=current.source_id,
                    )
                # Tras cada búsqueda: entre dos puede haber minutos de espera.
                self._try_pending_notifications(now)
        self._try_pending_notifications(now)
        return requests

    def _try_pending_notifications(self, now: datetime) -> None:
        try:
            self._send_pending_notifications(now)
        except Exception:  # noqa: BLE001 - un aviso roto no para la pasada
            _log.exception("Falló el aviso de búsquedas")

    def next_check_for(self, search: Search, now: datetime) -> datetime:
        """Siguiente pasada con el intervalo de la búsqueda y azar hacia abajo.

        Nunca supera `now + intervalo` medido en UTC, también con cambio de hora.
        """
        interval = self._refresh_interval(search)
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
        return target

    def _refresh_interval(self, search: Search) -> timedelta:
        """Intervalo de refresco de la búsqueda: el suyo o el valor por defecto."""
        hours = search.refresh_hours
        if hours is None:
            hours = self._config.default_search_refresh_hours
        return timedelta(hours=hours)

    async def preview(self, source_id: str, query: SearchQuery) -> SearchPage:
        """«Probar búsqueda»: una página sin guardar nada y sin hueco del Pacer."""
        source = get_source(source_id)
        now = self._clock()
        if self._guard.in_cooldown(source.id, now):
            raise RuntimeError(f"La tienda {source.name} está en pausa")
        picked = self._guard.pick_route(source.id, now)
        if picked is None:
            raise RuntimeError(f"La tienda {source.name} está en pausa")
        route, _ = picked
        try:
            return await asyncio.to_thread(
                self._reader.search, source, query, None, route.name, paced=False
            )
        except Blocked as exc:
            self._guard.handle_blocked(source.name, source.id, route, exc, self._clock())
            raise RuntimeError(
                f"{source.name} ha bloqueado la búsqueda: {exc}"
            ) from exc

    async def _check_search(self, search: Search, now: datetime) -> int:
        """Una búsqueda vencida; devuelve las peticiones hechas."""
        try:
            source = get_source(search.source_id)
        except KeyError:
            t = self._clock()
            message = f"Tienda de búsqueda desconocida: «{search.source_id}»"
            self._db.record_search_error(search.id, message, self.next_check_for(search, t))
            self._event("error", message, t, store_id=search.source_id)
            return 0

        if self._guard.in_cooldown(source.id, now) or self._guard.waking(source.id, now):
            return 0
        picked = self._guard.pick_route(source.id, now)
        if picked is None:
            return 0
        route, route_state = picked
        query = SearchQuery(
            text=search.query_text,
            min_price_cents=search.min_price_cents,
            max_price_cents=search.max_price_cents,
            category=search.category,
        )

        seen = self._db.seen_listing_ids(search.id)
        pages, requests, error = await self._fetch_pages(
            search, source, query, route, route_state, seen, now
        )
        # Búsqueda borrada o con el punto de partida reiniciado durante la pasada: no grabar
        # nada. Los demás filtros que valen son los de ahora, por si se han guardado otros.
        current = self._db.get_search(search.id)
        if current is None or _restarts_baseline(search, current):
            return requests
        if not pages:
            if error is not None:
                self._apply_search_error(search, source.id, error)
            return requests

        max_numeric = self._store_results(current, pages, seen, now)
        incomplete_passes = (
            current.incomplete_passes + 1 if error is not None else 0
        )
        await self._record_pass(
            current, source, pages, max_numeric, now, incomplete_passes
        )
        if error is not None:
            self._apply_search_error(search, source.id, error)
        return requests

    async def _fetch_pages(
        self,
        search: Search,
        source,
        query: SearchQuery,
        route,
        route_state,
        seen: set[str],
        now: datetime,
    ) -> tuple[list[SearchPage], int, _SearchError | None]:
        """Pide páginas hasta la condición de parada; un fallo corta pero conserva lo leído."""
        pages: list[SearchPage] = []
        requests = 0
        cursor: str | None = None
        max_pages = self._config.search_max_pages
        while len(pages) < max_pages:
            try:
                page = await asyncio.to_thread(
                    self._reader.search, source, query, cursor, route.name
                )
            except Blocked as exc:
                requests += 1
                t = self._clock()
                cooldown_end = self._guard.handle_blocked(
                    source.name,
                    source.id,
                    route,
                    exc,
                    t,
                    interval=self._refresh_interval(search),
                )
                return pages, requests, _SearchError("blocked", str(exc), t, cooldown_end)
            except AuthMissing as exc:
                requests += 1
                return pages, requests, _SearchError("authmissing", str(exc), self._clock())
            except ParseError as exc:
                requests += 1
                self._db.set_store_error(state_key(source.id, route.name), str(exc))
                return pages, requests, _SearchError("parse", str(exc), self._clock())
            except NetworkError as exc:
                requests += 1
                return pages, requests, _SearchError("network", str(exc), self._clock())
            except Exception as exc:  # noqa: BLE001 - una tienda rota no para la pasada
                requests += 1
                _log.exception("Error inesperado buscando %r", search.query_text)
                return pages, requests, _SearchError(
                    "unexpected", f"Error inesperado: {exc!r}", self._clock()
                )

            requests += 1
            if not pages:
                self._guard.mark_ok(source.name, source.id, route, route_state, self._clock())
            pages.append(page)
            cursor = page.next_cursor
            if cursor is None:
                break
            if (
                source.id == _WALLAPOP_SOURCE_ID
                and not page.listings
                and search.incomplete_passes == 0
            ):
                if search.last_checked_at is None:
                    break
                days = math.ceil(
                    (now - search.last_checked_at).total_seconds()
                    / _SECONDS_PER_DAY
                )
                if len(pages) >= days:
                    break
            # Sin orden por fecha, un id ya visto no dice que lo siguiente sea antiguo.
            # En una racha incompleta se lee hasta el tope para recuperar lo que falte.
            newest_first = getattr(source, "newest_first", True)
            if (
                search.incomplete_passes == 0
                and newest_first
                and {item.listing_id for item in page.listings} & seen
            ):
                break
        return pages, requests, None

    def _store_results(
        self, search: Search, pages: Sequence[SearchPage], seen: set[str], now: datetime
    ) -> int | None:
        """Guarda los listings no vistos; devuelve el mayor id numérico de la base."""
        baseline = search.baseline_at is None
        excluded = parse_excluded_words(search.excluded_words)
        query = SearchQuery(
            text=search.query_text,
            min_price_cents=search.min_price_cents,
            max_price_cents=search.max_price_cents,
            category=search.category,
        )
        processed: set[str] = set()
        max_numeric: int | None = (
            search.baseline_max_numeric_id if baseline else None
        )
        for page in pages:
            for listing in page.listings:
                if baseline and listing.numeric_id is not None:
                    if max_numeric is None or listing.numeric_id > max_numeric:
                        max_numeric = listing.numeric_id
                if listing.listing_id in processed or listing.listing_id in seen:
                    continue
                processed.add(listing.listing_id)
                if baseline:
                    self._db.add_search_result(
                        search.id,
                        listing,
                        first_seen_at=now,
                        in_baseline=True,
                        relist_of=None,
                        reappeared=False,
                        filtered=False,
                    )
                    continue
                filtered = self._is_filtered(search, query, excluded, listing)
                reappeared = self._reappeared(search, listing)
                relist_of = None
                if not filtered:
                    candidate = self._db.find_relist_candidate(
                        search.id,
                        normalized_title=normalize_title(listing.title),
                        price_cents=listing.price_cents,
                        seller=listing.seller,
                        since=now
                        - timedelta(days=self._config.relist_window_days),
                        before=now,
                    )
                    if candidate is not None:
                        relist_of = candidate.id
                self._db.add_search_result(
                    search.id,
                    listing,
                    first_seen_at=now,
                    in_baseline=False,
                    relist_of=relist_of,
                    reappeared=reappeared,
                    filtered=filtered,
                )
        return max_numeric

    def _is_filtered(self, search, query, excluded, listing) -> bool:
        if not price_in_range(listing.price_cents, query):
            return True
        if title_has_excluded(listing.title, excluded):
            return True
        return listing.seller is not None and self._db.is_seller_blocked(
            search.source_id, listing.seller, search.id
        )

    @staticmethod
    def _reappeared(search: Search, listing) -> bool:
        by_date = (
            listing.listed_at is not None
            and search.baseline_at is not None
            and listing.listed_at < search.baseline_at
        )
        by_id = (
            listing.numeric_id is not None
            and search.baseline_max_numeric_id is not None
            and listing.numeric_id <= search.baseline_max_numeric_id
        )
        return by_date or by_id

    async def _record_pass(
        self,
        search: Search,
        source,
        pages: Sequence[SearchPage],
        max_numeric: int | None,
        now: datetime,
        incomplete_passes: int,
    ) -> None:
        """Guarda el resultado de la pasada y avisa una vez si lleva demasiadas vacías."""
        saw_results = any(page.listings for page in pages)
        no_results = any(page.no_results for page in pages)
        if saw_results or search.empty_streak == 0:
            self._empty_alert_warned.discard(search.id)
        if saw_results:
            empty_streak = 0
            empty_alert_sent = False
        else:
            empty_streak = search.empty_streak + 1 if no_results else search.empty_streak
            empty_alert_sent = search.empty_alert_sent
        if (
            not saw_results
            and no_results
            and search.had_results
            and empty_streak >= self._config.search_empty_alert_after
            and not search.empty_alert_sent
        ):
            empty_alert_sent = self._send_empty_alert(
                search, source, empty_streak, now
            )
        baseline_at = None
        baseline_max_numeric_id = None
        if search.baseline_at is None:
            baseline_max_numeric_id = max_numeric
            if (
                incomplete_passes == 0
                or incomplete_passes >= _MAX_INCOMPLETE_BEFORE_BASELINE
            ):
                baseline_at = now
        self._db.record_search_pass(
            search.id,
            checked_at=now,
            next_check_at=self.next_check_for(search, now),
            had_results=saw_results,
            empty_streak=empty_streak,
            empty_alert_sent=empty_alert_sent,
            baseline_at=baseline_at,
            baseline_max_numeric_id=baseline_max_numeric_id,
            incomplete_passes=incomplete_passes,
        )

    def _send_empty_alert(
        self, search: Search, source, streak: int, now: datetime
    ) -> bool:
        """Avisa de demasiadas pasadas vacías; True si el aviso quedó creado."""
        if search.id not in self._empty_alert_warned:
            self._empty_alert_warned.add(search.id)
            self._event(
                "warning",
                f"La búsqueda «{search.query_text}» de {source.name} lleva {streak} "
                "pasadas sin resultados",
                now,
                store_id=source.id,
            )
        title, body = compose_empty_alert(search, source.name, streak)
        previous_at = search.last_checked_at or search.created_at
        dedupe_key = f"empty:{search.id}:{previous_at.isoformat()}"
        try:
            self._notifier.notify(
                title,
                body,
                level="normal",
                kind="empty",
                dedupe_key=dedupe_key,
            )
        except Exception:  # noqa: BLE001 - la pasada se guarda igual y se reintenta en la siguiente
            _log.exception("No se pudo crear el aviso de búsqueda sin resultados")
            return False
        return True

    def _send_pending_notifications(self, now: datetime) -> None:
        """Crea un aviso por búsqueda con los anuncios pendientes y los marca avisados.

        Si falló el paso de la cuenta antigua, se quedan pendientes hasta que haya una vía.
        """
        if self._db.mail_migration_pending() and not self._notifier.is_active():
            return
        pending = self._apply_suppress(self._db.pending_notifications(), now)
        if not pending:
            return
        for search_id, results in self._group_by_search_id(pending):
            search = self._db.get_search(search_id)
            if search is None:
                self._db.mark_notified([result.id for result in results], now)
                continue
            title, body, url, dedupe_key = compose_results_notification(
                search, self._store_name(search.source_id), results
            )
            self._notifier.notify(
                title,
                body,
                level="info",
                url=url,
                kind="results",
                data=notification_data(search, results),
                dedupe_key=dedupe_key,
            )
            # También cuando la clave ya existía (notify devuelve None): ya está avisado.
            self._db.mark_notified([result.id for result in results], now)

    @staticmethod
    def _group_by_search_id(
        results: Sequence[SearchResult],
    ) -> list[tuple[int, list[SearchResult]]]:
        """Agrupa por búsqueda conservando el orden de llegada."""
        groups: list[tuple[int, list[SearchResult]]] = []
        current_id: int | None = None
        for result in results:
            if result.search_id != current_id:
                current_id = result.search_id
                groups.append((current_id, []))
            groups[-1][1].append(result)
        return groups

    def _apply_suppress(
        self, results: list[SearchResult], now: datetime
    ) -> list[SearchResult]:
        """Marca avisados sin mandar resubidos ni reaparecidos de búsquedas con `suppress_relists`."""
        suppressing: dict[int, bool] = {}
        muted: list[SearchResult] = []
        for result in results:
            if result.relist_of is None and not result.reappeared:
                continue
            if result.search_id not in suppressing:
                search = self._db.get_search(result.search_id)
                suppressing[result.search_id] = search is not None and search.suppress_relists
            if suppressing[result.search_id]:
                muted.append(result)
        if not muted:
            return results
        self._db.mark_notified([result.id for result in muted], now)
        skipped = {result.id for result in muted}
        return [result for result in results if result.id not in skipped]

    def _apply_search_error(self, search: Search, store_id: str, error: _SearchError) -> None:
        """Registra el fallo de una página con el mismo trato que en la primera."""
        if error.kind == "blocked":
            if error.cooldown_end is not None:
                self._db.postpone_search(search.id, error.cooldown_end)
            return
        if error.kind == "network":
            next_check = error.at + timedelta(minutes=self._config.network_retry_minutes)
            self._db.record_search_error(search.id, error.message, next_check)
            if error.message != search.last_error:
                self._event("warning", error.message, error.at, store_id=store_id)
            return
        self._db.record_search_error(
            search.id, error.message, self.next_check_for(search, error.at)
        )
        if error.kind == "authmissing":
            if error.message != search.last_error:
                self._event("warning", error.message, error.at, store_id=store_id)
            return
        self._event("error", error.message, error.at, store_id=store_id)

    def _store_name(self, source_id: str) -> str:
        try:
            return get_source(source_id).name
        except KeyError:
            return source_id

    def _event(
        self,
        level: str,
        message: str,
        at: datetime,
        store_id: str | None = None,
        item_id: int | None = None,
    ) -> None:
        self._db.add_event(level, message, at, store_id=store_id, item_id=item_id)
