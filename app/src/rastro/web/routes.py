"""Rutas del portal: leen la petición, llaman a `db`/`views`/`monitor` y responden."""

import asyncio
import logging
import re
from collections.abc import Callable
from datetime import datetime
from urllib.parse import urlparse

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from markupsafe import Markup, escape

from rastro import timefmt
from rastro import REPOSITORY_URL, SINOPSIS_PROGRAMA, __version__
from rastro.chart import detail_chart
from rastro.db import (
    SETTING_DEFAULT_REFRESH_HOURS,
    SETTING_HEARTBEAT_AT,
    DuplicateItem,
    DuplicateUser,
)
from rastro.discogs_auth import SETTING_DISCOGS_TOKEN
from rastro.ebay_auth import SETTING_EBAY_APP_ID, SETTING_EBAY_CERT_ID
from rastro.ebay_deletion import verification_token
from rastro.egress import merged_state, state_key
from rastro.fetcher import AuthMissing, NetworkError
from rastro.photos import large_photo_url
from rastro.searches import all_sources, get_source
from rastro.stores import all_stores, find_store, get_store
from rastro.stores.base import (
    Blocked,
    ParseError,
    ProductNotFound,
    UnsupportedUrl,
    format_eur,
)
from rastro.tunnel import DEFAULT_PORT, fingerprints, parse_form
from rastro.web import views
from rastro.web.auth import (
    DUMMY_HASH,
    FLASH_COOKIE,
    SECONDS_PER_DAY,
    SESSION_COOKIE,
    hash_password,
    verify_password,
)
from rastro.web.views import Flash

_log = logging.getLogger(__name__)

router = APIRouter()

SHORT_HOSTS = {"amzn.eu", "amzn.to", "a.co"}
EVENT_LEVELS = ("info", "warning", "error")
LEVEL_NAMES = {"info": "info", "warning": "aviso", "error": "error"}
READINGS_LIMIT = 100
EVENTS_LIMIT = 200
HOME_LIMIT = 100
SEEN_ADS_LIMIT = 500
SHORT_LINK_ERROR = (
    "Los enlaces cortos (amzn.eu, amzn.to) no sirven: abre el producto y copia "
    "el enlace completo."
)
NO_STORE_ERROR = "Ese enlace no es de Amazon.es ni de PcComponentes."
EMPTY_URL_ERROR = "Escribe un enlace."


# --- ayudas generales -----------------------------------------------------


def _see_other(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def _is_https(request: Request) -> bool:
    """True si la petición llegó por https."""
    return request.url.scheme == "https"


def _client_address(request: Request) -> str:
    """Dirección del cliente que pide el login."""
    return request.client.host if request.client is not None else ""


def _origin_ok(request: Request) -> bool:
    origin = request.headers.get("origin")
    if origin is None:
        return True
    try:
        netloc = urlparse(origin).netloc
    except ValueError:
        return False
    return netloc == request.headers.get("host", "")


def _reject_origin(request: Request) -> Response | None:
    if _origin_ok(request):
        return None
    return Response("Origen no permitido", status_code=403, media_type="text/plain")


def _session_user(request: Request):
    state = request.app.state
    session = state.sessions.read(request.cookies.get(SESSION_COOKIE))
    if session is None:
        return None
    user_id, epoch = session
    user = state.db.get_user(user_id)
    if user is None or user.session_epoch != epoch:
        return None
    return user


def _guard(request: Request):
    state = request.app.state
    if state.db.count_users() == 0:
        return _see_other("/setup")
    user = _session_user(request)
    if user is None:
        return _see_other("/login")
    return user


def _set_session(request: Request, response: Response, user) -> Response:
    state = request.app.state
    response.set_cookie(
        SESSION_COOKIE,
        state.sessions.issue(user.id, user.session_epoch),
        max_age=state.config.session_days * SECONDS_PER_DAY,
        httponly=True,
        samesite="lax",
        path="/",
        secure=_is_https(request),
    )
    return response


def _flash_cookie(request: Request, response: Response, flash: Flash) -> Response:
    value = request.app.state.flashes.dump([flash])
    response.set_cookie(
        FLASH_COOKIE,
        value,
        httponly=True,
        samesite="lax",
        path="/",
        secure=_is_https(request),
    )
    return response


def _flash_redirect(
    request: Request, path: str, kind: str, text: str, **link: str
) -> Response:
    return _flash_cookie(request, _see_other(path), Flash(kind, text, **link))


def _render(
    request: Request,
    name: str,
    context: dict,
    *,
    status: int = 200,
    flashes: list[Flash] | None = None,
) -> Response:
    state = request.app.state
    if flashes is None:
        flashes = state.flashes.load(request.cookies.get(FLASH_COOKIE))
        delete = bool(flashes)
    else:
        delete = False
    ctx = {"flashes": flashes}
    ctx.update(context)
    response = state.templates.TemplateResponse(request, name, ctx, status_code=status)
    response.headers["Cache-Control"] = "no-store"
    if delete:
        response.delete_cookie(FLASH_COOKIE, secure=_is_https(request))
    return response


# --- reordenar arrastrando ------------------------------------------------


REORDER_SAVED = "Orden guardado"
REORDER_STALE = "La lista ha cambiado: recarga la página."


def _reorder_error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"ok": False, "error": message}, status_code=status)


# Mayor entero que admite SQLite; por encima, el conector lanza OverflowError.
MAX_DB_ID = 2**63 - 1


def _parse_id(raw: str) -> int | None:
    """Entero que cabe en un id de SQLite, o None si no es numérico o se sale."""
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if 0 <= value <= MAX_DB_ID else None


def _parse_reorder_ids(raw: str) -> list[int]:
    """Ids separados por comas; vacío es lista vacía, el resto debe ser numérico."""
    text = raw.strip()
    if not text:
        return []
    ids: list[int] = []
    for part in text.split(","):
        token = part.strip()
        value = _parse_id(token) if token.isdigit() else None
        if value is None:
            raise ValueError(REORDER_STALE)
        ids.append(value)
    return ids


def _apply_reorder(
    reorder: Callable[[str, list[int]], None], key: str, raw_ids: str
) -> JSONResponse:
    try:
        ids = _parse_reorder_ids(raw_ids)
    except ValueError:
        return _reorder_error(REORDER_STALE, 422)
    try:
        reorder(key, ids)
    except ValueError as exc:
        return _reorder_error(str(exc), 422)
    return JSONResponse({"ok": True, "message": REORDER_SAVED})


# --- datos comunes de cabecera --------------------------------------------


def _default_refresh_hours(request: Request) -> int:
    state = request.app.state
    raw = state.db.get_setting(SETTING_DEFAULT_REFRESH_HOURS)
    return int(raw) if raw is not None else state.config.default_refresh_hours


def _heartbeat(db) -> datetime | None:
    raw = db.get_setting(SETTING_HEARTBEAT_AT)
    return datetime.fromisoformat(raw) if raw else None


def _header_stores(db) -> list:
    """Tiendas de precio y las de búsqueda que tengan alguna búsqueda activa."""
    search_ids = {source.id for source in all_sources()}
    active = {search.source_id for search in db.list_searches() if search.active}
    return [
        store
        for store in all_stores()
        if store.id not in search_ids or store.id in active
    ]


def _search_shops(db) -> list[dict]:
    """Tiendas con búsquedas, en el orden de `all_sources()`, con sus búsquedas."""
    searches_by_source: dict[str, list] = {}
    for search in db.list_searches():
        searches_by_source.setdefault(search.source_id, []).append(search)
    return [
        {
            "id": source.id,
            "name": source.name,
            "searches": searches_by_source[source.id],
        }
        for source in all_sources()
        if source.id in searches_by_source
    ]


def _header_context(request: Request, user, page_id: str) -> dict:
    state = request.app.state
    db = state.db
    now = state.clock()
    unseen_counts = db.count_unseen_by_search()
    items = db.list_items()
    fired = sum(
        1
        for item in items
        if item.alert_below_fired or item.alert_above_fired
    )
    stores = [
        (store.id, store.name, _merged_store_state(db, state.routes, store.id, now))
        for store in _header_stores(db)
    ]
    cycle, store_statuses, sys_summary_text = views.system_summary(
        _heartbeat(db), now, state.config.loop_interval_seconds, state.tz, stores
    )
    shops = [
        {
            "id": shop["id"],
            "name": shop["name"],
            "searches": [
                {
                    "id": search.id,
                    "text": search.query_text,
                    "unseen": unseen_counts.get(search.id, 0),
                    "active": search.active,
                }
                for search in shop["searches"]
            ],
        }
        for shop in _search_shops(db)
    ]
    sidebar = {
        "new_total": sum(unseen_counts.values()),
        "shops": shops,
        "items_total": len(items),
        "items_fired": fired,
        "status": views.sidebar_status(cycle, store_statuses),
    }
    return {
        "user": user,
        "page_id": page_id,
        "now": now,
        "tz": state.tz,
        "cycle": cycle,
        "stores": store_statuses,
        "sys_summary_text": sys_summary_text,
        "fired_count": fired,
        "unseen_total": sum(unseen_counts.values()),
        "sidebar": sidebar,
        "current_search_id": None,
        "default_refresh_hours": _default_refresh_hours(request),
        "notifications_active": state.notifier.is_active(),
        "user_name": getattr(user, "username", ""),
    }


# --- panel -----------------------------------------------------------------


def _alert_text(item) -> tuple[str, str]:
    parts: list[str] = []
    spoken: list[str] = []
    if item.alert_below_cents is not None:
        parts.append(f"< {format_eur(item.alert_below_cents)}")
        spoken.append(f"avisar si baja de {format_eur(item.alert_below_cents)}")
    if item.alert_above_cents is not None:
        parts.append(f"> {format_eur(item.alert_above_cents)}")
        spoken.append(f"avisar si sube de {format_eur(item.alert_above_cents)}")
    if item.alert_any_change:
        parts.append("±")
        spoken.append("avisar ante cualquier cambio")
    if not spoken:
        return "", ""
    prefix = "Alertas: " if len(spoken) > 1 else "Alerta: "
    return " · ".join(parts), prefix + " o si ".join(spoken)


def _hit_text(item) -> str:
    """Texto del aviso disparado de la fila, o vacío."""
    if item.alert_below_fired and item.alert_below_cents is not None:
        return f"Por debajo de tu aviso de {format_eur(item.alert_below_cents)}"
    if item.alert_above_fired and item.alert_above_cents is not None:
        return f"Por encima de tu aviso de {format_eur(item.alert_above_cents)}"
    return ""


def _panel_row(request: Request, item, readings, priced, state_name, alert) -> dict:
    state = request.app.state
    now = state.clock()
    tz = state.tz
    delta = views.current_variation(item.last_price_cents, priced)
    checked_iso = checked_title = checked_relative = ""
    if item.last_checked_at is not None:
        checked_iso = item.last_checked_at.isoformat()
        checked_title = timefmt.date_time(item.last_checked_at, tz)
        checked_relative = timefmt.relative_past(item.last_checked_at, now)
    alert_text, alert_vh = _alert_text(item)
    return {
        "item": item,
        "display_name": item.display_name,
        "state": state_name,
        "alert_state": alert,
        "delta": delta,
        "price_text": views.price_text(item.last_price_cents),
        "image_url": views.photo_url(item.image_url),
        "hit_text": _hit_text(item),
        "checked_iso": checked_iso,
        "checked_title": checked_title,
        "checked_relative": checked_relative,
        "alert_text": alert_text,
        "alert_vh": alert_vh,
    }


def _merged_store_state(db, routes, store_id: str, now: datetime):
    """Vista de la tienda a partir del estado de cada una de sus rutas."""
    return merged_state(
        store_id,
        [
            db.get_store_state(state_key(store_id, route.name))
            for route in routes()
        ],
        now,
    )


def _is_paused(store_state, now: datetime) -> bool:
    return store_state.blocked_until is not None and store_state.blocked_until > now


def _free_route(state, store_id: str, now: datetime):
    """Ruta lista sin pausa con menos hueco pendiente, o None si no hay ninguna."""
    free_routes = [
        route
        for route in state.routes()
        if not _is_paused(state.db.get_store_state(state_key(store_id, route.name)), now)
    ]
    if not free_routes:
        return None
    return min(free_routes, key=lambda item: state.reader.wait_time(store_id, item.name))


def _panel_rows_by_store(request: Request, db, items, now: datetime) -> dict[str, list[dict]]:
    rows_by_store: dict[str, list[dict]] = {}
    for item in items:
        readings = db.readings(item.id)
        store_state = _merged_store_state(
            db, request.app.state.routes, item.store_id, now
        )
        rows_by_store.setdefault(item.store_id, []).append(
            _panel_row(
                request,
                item,
                readings,
                views.priced_cents(readings),
                views.item_state(item, _is_paused(store_state, now)),
                views.alert_state(item),
            )
        )
    return rows_by_store


def _panel_store(store, rows: list[dict], db, routes, now: datetime, tz) -> dict:
    store_state = _merged_store_state(db, routes, store.id, now)
    paused, _, badge = views.pause_texts(store.name, store_state, now, tz)
    return {
        "id": store.id,
        "name": store.name,
        "paused": paused,
        "blocked_text": badge,
        "error": bool(store_state.last_error),
        "rows": rows,
    }


def _panel_data(request: Request) -> dict:
    state = request.app.state
    db = state.db
    now = state.clock()
    items = db.list_items()
    rows_by_store = _panel_rows_by_store(request, db, items, now)
    stores_with_items = [
        _panel_store(store, rows_by_store[store.id], db, state.routes, now, state.tz)
        for store in all_stores()
        if store.id in rows_by_store
    ]
    with_alert = any(
        item.alert_below_cents is not None
        or item.alert_above_cents is not None
        or item.alert_any_change
        for item in items
    )
    return {
        "items": items,
        "stores_with_items": stores_with_items,
        "needs_notifications": with_alert and not state.notifier.is_active(),
    }


def _default_detail_item(stores_with_items: list[dict]):
    """Primer artículo con aviso disparado o, si no hay, el primero pintado."""
    ordered = [row["item"] for store in stores_with_items for row in store["rows"]]
    for item in ordered:
        if item.alert_below_fired or item.alert_above_fired:
            return item
    return ordered[0] if ordered else None


def _render_prices(
    request: Request,
    user,
    *,
    page_id: str = "prices",
    status: int = 200,
    errors: dict | None = None,
    form: dict | None = None,
    item=None,
    show_all: bool = False,
    detail_errors: dict | None = None,
    detail_form: dict | None = None,
    pane_open: bool = False,
) -> Response:
    context = _header_context(request, user, page_id)
    panel = _panel_data(request)
    detail_item = item if item is not None else _default_detail_item(panel["stores_with_items"])
    context.update(panel)
    context["errors"] = errors or {}
    context["form"] = form or {}
    context["detail"] = (
        None
        if detail_item is None
        else _detail_data(
            request,
            detail_item,
            show_all=show_all,
            errors=detail_errors,
            form=detail_form,
        )
    )
    context["pane_open"] = pane_open
    context["current_item_id"] = None if detail_item is None else detail_item.id
    return _render(request, "prices.html", context, status=status)


# --- detalle ---------------------------------------------------------------


def _chart_html(item, readings, tz) -> Markup:
    return Markup(
        detail_chart(
            item.id, readings, item.alert_below_cents, item.alert_above_cents, tz
        )
    )


def _detail_data(request: Request, item, *, show_all: bool = False, errors=None, form=None) -> dict:
    state = request.app.state
    db = state.db
    now = state.clock()
    tz = state.tz
    readings = db.readings(item.id)
    stats = db.item_stats(item.id)
    store = get_store(item.store_id)
    paused, blocked_text, paused_badge = views.pause_texts(
        store.name,
        _merged_store_state(db, state.routes, store.id, now),
        now,
        tz,
    )
    rows = views.reading_rows(readings, tz)
    image = views.photo_url(item.image_url)
    data = {
        "item": item,
        "display_name": item.display_name,
        "store": store,
        "stats": stats,
        "image_url": image,
        "large_image_url": large_photo_url(image),
        "delta": views.current_variation(
            item.last_price_cents, views.priced_cents(readings)
        ),
        "price_text": views.price_text(item.last_price_cents),
        "chart": _chart_html(item, readings, tz),
        "readings": rows if show_all else rows[:READINGS_LIMIT],
        "total": len(rows),
        "show_all": show_all,
        "paused": paused,
        "blocked_text": blocked_text,
        "paused_badge": paused_badge,
        "form": views.item_settings_form(item) if form is None else form,
        "errors": errors or {},
    }
    data["shown"] = len(data["readings"])
    data.update(views.stats_texts(stats, readings, tz))
    data.update(views.check_texts(item, now, tz))
    return data


def _render_not_found(request: Request, user, message: str = "Ese artículo no existe") -> Response:
    context = _header_context(request, user, "")
    context["message"] = message
    return _render(request, "not_found.html", context, status=404)


def _item_from_path(request: Request, raw_id: str):
    """Artículo de la ruta, o None si el id no es numérico o no existe."""
    item_id = _parse_id(raw_id)
    return request.app.state.db.get_item(item_id) if item_id is not None else None


# --- novedades y ficha de anuncio -----------------------------------------


def _ad_context(request: Request, result, *, back: str, close_url: str, search=None) -> dict:
    """Datos de la ficha de un anuncio para `_ad_pane.html`."""
    state = request.app.state
    now = state.clock()
    tz = state.tz
    if search is None:
        search = state.db.get_search(result.search_id)
    source_id = search.source_id if search is not None else ""
    store_name = _source_name(source_id) if source_id else ""
    image = views.photo_url(result.image_url)
    return {
        "id": result.id,
        "search_id": result.search_id,
        "title": views.calm_title(result.title),
        "image_url": image,
        "large_image_url": large_photo_url(image),
        "price_text": views.price_text(result.price_cents),
        "url": result.url,
        "store_name": store_name,
        "search_text": search.query_text if search is not None else "",
        "found_relative": timefmt.relative_past(result.first_seen_at, now),
        "found_iso": result.first_seen_at.isoformat(),
        "found_title": timefmt.date_time(result.first_seen_at, tz),
        "notes": views.ad_notes(result, tz),
        "seller": result.seller,
        "back": back,
        "close_url": close_url,
    }


def _ad_row(
    request: Request,
    result,
    *,
    search,
    page: str,
    store_filter: str = "",
    current_id: int | None = None,
) -> dict:
    """Fila de anuncio para `_ad_list.html`."""
    state = request.app.state
    tz = state.tz
    parts: list[str] = []
    if page == "home":
        if search is not None:
            parts.append(search.query_text)
            parts.append(_source_name(search.source_id))
    parts.append(timefmt.hour_minute(result.first_seen_at, tz))
    parts.extend(views.ad_notes(result, tz))
    is_new = result.seen_at is None and not result.in_baseline
    if page == "home":
        prefix = f"/?store={store_filter}&ad=" if store_filter else "/?ad="
        href = f"{prefix}{result.id}"
    else:
        href = f"/searches/{result.search_id}?ad={result.id}"
    return {
        "id": result.id,
        "search_id": result.search_id,
        "title": views.calm_title(result.title),
        "image_url": views.photo_url(result.image_url),
        "price_text": views.price_text(result.price_cents),
        "is_new": is_new,
        "meta": " · ".join(part for part in parts if part),
        "href": href,
        "fragment": f"/ads/{result.id}?from={page}",
        "current": result.id == current_id,
    }


def _ad_param_id(request: Request) -> int | None:
    raw = request.query_params.get("ad")
    return _parse_id(raw) if raw is not None else None


@router.get("/")
def home(request: Request) -> Response:
    user = _guard(request)
    if isinstance(user, Response):
        return user
    state = request.app.state
    db = state.db
    now = state.clock()
    tz = state.tz
    shops = _search_shops(db)
    shop_ids = {shop["id"] for shop in shops}
    raw_store = request.query_params.get("store", "")
    store_filter = raw_store if raw_store in shop_ids else ""

    searches = {search.id: search for search in db.list_searches()}
    ad_raw = _ad_param_id(request)
    chosen = db.get_search_result(ad_raw) if ad_raw is not None else None
    if chosen is not None:
        db.mark_result_seen(chosen.id, now)
    results = db.list_recent_results(store_filter or None, limit=HOME_LIMIT)
    limited = len(results) == HOME_LIMIT
    selected = chosen if chosen is not None else (results[0] if results else None)
    selected_id = selected.id if selected is not None else None
    rows_by_result = {
        result.id: _ad_row(
            request,
            result,
            search=searches.get(result.search_id),
            page="home",
            store_filter=store_filter,
            current_id=selected_id,
        )
        for result in results
    }
    days = [
        {"title": group["title"], "ads": [rows_by_result[r.id] for r in group["ads"]]}
        for group in views.group_by_day(results, tz, now)
    ]
    unseen_in_view = sum(
        count
        for search_id, count in db.count_unseen_by_search().items()
        if not store_filter or searches[search_id].source_id == store_filter
    )
    close_url = f"/?store={store_filter}" if store_filter else "/"
    ad = (
        None
        if selected is None
        else _ad_context(
            request,
            selected,
            back="home",
            close_url=close_url,
            search=searches.get(selected.search_id),
        )
    )
    context = _header_context(request, user, "home")
    context.update(
        {
            "store_filter": store_filter,
            "filter_stores": [{"id": shop["id"], "name": shop["name"]} for shop in shops],
            "unseen_in_view": unseen_in_view,
            "max_result_id": max((result.id for result in results), default=0),
            "days": days,
            "ad": ad,
            "pane_open": chosen is not None,
            "limited": limited,
        }
    )
    return _render(request, "home.html", context)


@router.get("/prices")
def prices_page(request: Request) -> Response:
    user = _guard(request)
    if isinstance(user, Response):
        return user
    return _render_prices(request, user, page_id="prices", pane_open=False)


@router.get("/ads/{result_id}")
def ad_fragment(request: Request, result_id: str) -> Response:
    if _session_user(request) is None:
        return Response("Sesión no iniciada", status_code=401, media_type="text/plain")
    identifier = _parse_id(result_id)
    state = request.app.state
    result = state.db.get_search_result(identifier) if identifier is not None else None
    if result is None:
        return Response("Anuncio no encontrado", status_code=404, media_type="text/plain")
    state.db.mark_result_seen(result.id, state.clock())
    source = request.query_params.get("from", "home")
    back = "search" if source == "search" else "home"
    close_url = f"/searches/{result.search_id}" if back == "search" else "/"
    ad = _ad_context(request, result, back=back, close_url=close_url)
    html = state.templates.get_template("_ad_pane.html").render({"ad": ad})
    return Response(
        html,
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/seen")
def mark_seen(
    request: Request,
    max_id: str = Form(""),
    search_id: str = Form(""),
    source_id: str = Form(""),
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    parsed_max = _parse_id(max_id)
    if parsed_max is None:
        return Response("max_id no es un id válido", status_code=422, media_type="text/plain")
    parsed_search: int | None = None
    if search_id.strip():
        parsed_search = _parse_id(search_id)
        if parsed_search is None:
            return Response(
                "search_id no es un id válido", status_code=422, media_type="text/plain"
            )
    parsed_source = source_id.strip() or None
    if parsed_source is not None and parsed_source not in {s.id for s in all_sources()}:
        return Response("source_id no es una tienda", status_code=422, media_type="text/plain")
    state = request.app.state
    state.db.mark_seen_up_to(
        parsed_max,
        state.clock(),
        search_id=parsed_search,
        source_id=parsed_source,
    )
    if parsed_search is not None:
        target = f"/searches/{parsed_search}"
    elif parsed_source is not None:
        target = f"/?store={parsed_source}"
    else:
        target = "/"
    return _flash_redirect(request, target, "success", "Marcado como visto.")


@router.post("/seen/ads")
def mark_ads_seen(request: Request, ids: str = Form("")) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    if _session_user(request) is None:
        return Response("Sesión no iniciada", status_code=401, media_type="text/plain")
    try:
        parsed = _parse_reorder_ids(ids)
    except ValueError:
        return Response(
            "ids no es una lista válida de anuncios", status_code=422, media_type="text/plain"
        )
    if not parsed:
        return Response("ids está vacío", status_code=422, media_type="text/plain")
    if len(parsed) > SEEN_ADS_LIMIT:
        return Response(
            f"Demasiados anuncios: máximo {SEEN_ADS_LIMIT} por envío",
            status_code=422,
            media_type="text/plain",
        )
    state = request.app.state
    state.db.mark_results_seen(parsed, state.clock())
    return Response(status_code=204)


# --- rutas de acceso -------------------------------------------------------


@router.get("/setup")
def setup_form(request: Request) -> Response:
    if request.app.state.db.count_users() > 0:
        return _see_other("/login")
    return _render(
        request,
        "setup.html",
        {"user": None, "page_id": "auth", "errors": {}, "form": {}},
    )


@router.post("/setup")
def setup(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    password_repeat: str = Form(""),
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    state = request.app.state
    if state.db.count_users() > 0:
        return _see_other("/login")
    name = username.strip()
    errors: dict[str, str] = {}
    if not name:
        errors["username"] = "Escribe un nombre de usuario."
    elif len(name) > 64:
        errors["username"] = "El nombre de usuario no puede pasar de 64 caracteres."
    if len(password) < 8:
        errors["password"] = "La contraseña necesita 8 caracteres o más."
    if password != password_repeat:
        errors["password_repeat"] = "Las contraseñas no coinciden."
    if errors:
        return _render(
            request,
            "setup.html",
            {"user": None, "page_id": "auth", "errors": errors, "form": {"username": name}},
            status=422,
        )
    try:
        user = state.db.create_first_user(name, hash_password(password), state.clock())
    except DuplicateUser:
        return _see_other("/login")
    state.db.add_event("info", f"Usuario {name} creado", state.clock())
    return _set_session(request, _see_other("/"), user)


@router.get("/login")
def login_form(request: Request) -> Response:
    state = request.app.state
    if state.db.count_users() == 0:
        return _see_other("/setup")
    if _session_user(request) is not None:
        return _see_other("/")
    return _render(
        request,
        "login.html",
        {"user": None, "page_id": "auth", "errors": {}, "form": {}},
    )


@router.post("/login")
def login(
    request: Request, username: str = Form(""), password: str = Form("")
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    state = request.app.state
    if state.db.count_users() == 0:
        return _see_other("/setup")
    name = username.strip()
    errors: dict[str, str] = {}
    if not name:
        errors["username"] = "Escribe el usuario."
    if not password:
        errors["password"] = "Escribe la contraseña."
    form = {"username": name}
    if errors:
        return _render(
            request,
            "login.html",
            {"user": None, "page_id": "auth", "errors": errors, "form": form},
            status=422,
        )
    address = _client_address(request)
    wait = state.login_limiter.begin_attempt(address)
    if wait > 0:
        response = _render(
            request,
            "login.html",
            {
                "user": None,
                "page_id": "auth",
                "errors": {
                    "password": (
                        "Demasiados intentos fallidos. Espera "
                        f"{wait} segundos antes de volver a intentarlo."
                    )
                },
                "form": form,
            },
            status=429,
            flashes=[],
        )
        response.headers["Retry-After"] = str(wait)
        return response
    user = state.db.get_user_by_name(name)
    if user is None:
        verify_password(DUMMY_HASH, password)
        ok = False
    else:
        ok = verify_password(user.password_hash, password)
    if not ok:
        flash = Flash("error", "Usuario o contraseña incorrectos.")
        return _render(
            request,
            "login.html",
            {"user": None, "page_id": "auth", "errors": {}, "form": form},
            status=401,
            flashes=[flash],
        )
    state.login_limiter.record_success(address)
    return _set_session(request, _see_other("/"), user)


@router.post("/logout")
def logout(request: Request) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    state = request.app.state
    user = _session_user(request)
    if user is not None:
        state.db.close_sessions(user.id)
    response = _see_other("/login")
    response.delete_cookie(SESSION_COOKIE, secure=_is_https(request))
    return response


@router.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


# --- panel y alta ----------------------------------------------------------


def _duplicate_error(item) -> Markup:
    """Error de artículo ya seguido, con enlace a su ficha."""
    return Markup(
        f'Ya sigues este artículo: «{escape(item.display_name)}». '
        f'<a href="/items/{item.id}">Ver ficha</a>'
    )


def _read_error(exc: Exception) -> str:
    return f"No se pudo leer el producto: {exc}. Prueba de nuevo en unos minutos."


def _validate_url(db, raw: str) -> tuple[object | None, str, dict[str, str]]:
    """Valida el enlace y comprueba repetidos; devuelve tienda, canónica y errores."""
    if not raw:
        return None, "", {"url": EMPTY_URL_ERROR}
    try:
        host = (urlparse(raw).hostname or "").lower()
        if host in SHORT_HOSTS:
            return None, "", {"url": SHORT_LINK_ERROR}
        store = find_store(raw)
        canonical = store.canonical_url(raw)
    except (UnsupportedUrl, ValueError):
        return None, "", {"url": NO_STORE_ERROR}
    existing = db.get_item_by_url(canonical)
    if existing is not None:
        return store, canonical, {"url": _duplicate_error(existing)}
    return store, canonical, {}


def _duplicate_panel(request: Request, user, canonical: str, form: dict) -> Response:
    existing = request.app.state.db.get_item_by_url(canonical)
    return _render_prices(
        request,
        user,
        status=422,
        errors={"url": _duplicate_error(existing)},
        form=form,
    )


def _add_item_in_pause(
    request: Request,
    user,
    store,
    canonical: str,
    blocked_until: datetime,
    form: dict,
    alias: str | None,
) -> Response:
    """Alta sin leer porque la tienda está en pausa (contrato, paso 3)."""
    state = request.app.state
    now = state.clock()
    try:
        state.db.add_item(store.id, canonical, canonical, None, now, now, alias=alias)
    except DuplicateItem:
        return _duplicate_panel(request, user, canonical, form)
    local = blocked_until.astimezone(state.tz)
    return _flash_redirect(
        request,
        "/prices",
        "info",
        f"Añadido. {store.name} está en pausa hasta las {local:%H:%M}; "
        "la primera lectura se hará después.",
    )


async def _read_and_add_item(
    request: Request, store, canonical: str, route, alias: str | None = None
) -> tuple[object | None, object | None, str]:
    """Lee el producto y lo guarda; `(item, snapshot, "")` o `(None, None, error)`.

    Deja el artículo listo con su primera lectura. Lanza `DuplicateItem` si ya
    existe el enlace, para que cada llamante decida cómo avisar.
    """
    state = request.app.state
    try:
        snapshot = await asyncio.to_thread(
            state.reader.read, store, canonical, route.name, paced=False
        )
    except Blocked as exc:
        state.monitor.handle_blocked(store, route, exc, state.clock())
        return None, None, _read_error(exc)
    except AuthMissing as exc:
        return None, None, str(exc)
    except (ProductNotFound, ParseError, NetworkError) as exc:
        if isinstance(exc, ParseError):
            state.db.add_event("error", str(exc), state.clock(), store_id=store.id)
        return None, None, _read_error(exc)
    t = state.clock()
    item = state.db.add_item(
        store.id, canonical, snapshot.title, snapshot.image_url, t, t, alias=alias
    )
    state.db.record_reading(
        item.id,
        t,
        snapshot.price_cents,
        snapshot.available,
        None,
        None,
        state.monitor.next_check_for(item, t),
    )
    state.db.set_store_ok(state_key(store.id, route.name), t)
    state.db.add_event(
        "info", f"Añadido: {item.display_name}", t, store_id=store.id, item_id=item.id
    )
    return item, snapshot, ""


async def _add_item_with_read(
    request: Request, user, store, canonical: str, route, form: dict, alias: str | None
) -> Response:
    """Alta leyendo el producto ahora (contrato, paso 4), sin esperar huecos."""
    try:
        item, snapshot, error = await _read_and_add_item(
            request, store, canonical, route, alias
        )
    except DuplicateItem:
        return _duplicate_panel(request, user, canonical, form)
    if item is None:
        return _render_prices(request, user, status=422, errors={"url": error}, form=form)
    price = "sin stock" if snapshot.price_cents is None else format_eur(snapshot.price_cents)
    return _flash_redirect(
        request, "/prices", "success", f"Añadido: «{item.display_name}». Precio: {price}."
    )


@router.post("/items")
async def add_item(
    request: Request, url: str = Form(""), alias: str = Form("")
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    state = request.app.state
    raw = url.strip()
    alias_raw = alias.strip()
    parsed_alias, alias_error = views.parse_alias(alias_raw)
    store, canonical, errors = _validate_url(state.db, raw)
    if alias_error:
        errors["alias"] = alias_error
    form = {"url": raw, "alias": alias_raw}
    if errors:
        return _render_prices(request, user, status=422, errors=errors, form=form)
    now = state.clock()
    store_state = _merged_store_state(state.db, state.routes, store.id, now)
    if store_state.blocked_until is not None and store_state.blocked_until > now:
        return _add_item_in_pause(
            request, user, store, canonical, store_state.blocked_until, form, parsed_alias
        )
    route = _free_route(state, store.id, now)
    if route is None:
        return _render_prices(
            request,
            user,
            status=422,
            errors={"url": _read_error(Blocked("sin ruta libre"))},
            form=form,
        )
    return await _add_item_with_read(
        request, user, store, canonical, route, form, parsed_alias
    )


@router.post("/items/reorder")
def reorder_items(
    request: Request, store_id: str = Form(""), ids: str = Form("")
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    if isinstance(_guard(request), Response):
        return _reorder_error("Sesión no iniciada: vuelve a entrar.", 401)
    db = request.app.state.db
    if store_id not in [store.id for store in all_stores()]:
        return _reorder_error("Esa tienda no existe.", 404)
    return _apply_reorder(db.reorder_items, store_id, ids)


# --- detalle del artículo --------------------------------------------------


@router.get("/items/{item_id}")
def item_detail(request: Request, item_id: str) -> Response:
    user = _guard(request)
    if isinstance(user, Response):
        return user
    item = _item_from_path(request, item_id)
    if item is None:
        return _render_not_found(request, user)
    show_all = request.query_params.get("lecturas") == "todas"
    return _render_prices(
        request, user, page_id="item", item=item, show_all=show_all, pane_open=True
    )


@router.post("/items/{item_id}/check")
def check_item(request: Request, item_id: str) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    state = request.app.state
    item = _item_from_path(request, item_id)
    if item is None:
        return _render_not_found(request, user)
    store = get_store(item.store_id)
    now = state.clock()
    store_state = _merged_store_state(state.db, state.routes, store.id, now)
    if store_state.blocked_until is not None and store_state.blocked_until > now:
        local = store_state.blocked_until.astimezone(state.tz)
        return _flash_redirect(
            request,
            f"/items/{item.id}",
            "info",
            f"{store.name} está en pausa hasta las {local:%H:%M}.",
        )
    state.db.postpone_item(item.id, now)
    state.monitor.wake()
    return _flash_redirect(
        request,
        f"/items/{item.id}",
        "info",
        "Comprobación en cola. El precio se actualizará en unos segundos; "
        "recarga la página.",
    )


@router.post("/items/{item_id}/delete")
def delete_item(request: Request, item_id: str) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    state = request.app.state
    item = _item_from_path(request, item_id)
    if item is None:
        return _render_not_found(request, user)
    count = len(state.db.readings(item.id))
    state.db.delete_item(item.id)
    state.db.add_event(
        "info",
        f"Borrado: {item.display_name}",
        state.clock(),
        store_id=item.store_id,
        item_id=item.id,
    )
    return _flash_redirect(
        request, "/prices", "success", f"Artículo borrado junto con sus {count} lecturas."
    )


@router.post("/items/{item_id}/settings")
def update_item_settings(
    request: Request,
    item_id: str,
    alias: str = Form(""),
    refresh_hours: str = Form(""),
    alert_below: str = Form(""),
    alert_above: str = Form(""),
    alert_any_change: str = Form(""),
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    state = request.app.state
    item = _item_from_path(request, item_id)
    if item is None:
        return _render_not_found(request, user)
    parsed = views.parse_item_settings(
        refresh_hours,
        alert_below,
        alert_above,
        alert_any_change,
        state.config.min_refresh_hours,
        state.config.max_refresh_hours,
        alias_raw=alias,
    )
    if parsed.errors:
        form = {
            "alias": alias,
            "refresh_hours": refresh_hours,
            "alert_below": alert_below,
            "alert_above": alert_above,
            "alert_any_change": bool(alert_any_change.strip()),
        }
        return _render_prices(
            request,
            user,
            page_id="item",
            status=422,
            item=item,
            detail_errors=parsed.errors,
            detail_form=form,
            pane_open=True,
        )
    previous_refresh = item.refresh_hours
    updated = state.db.update_item_settings(
        item.id,
        parsed.refresh_hours,
        parsed.alert_below_cents,
        parsed.alert_above_cents,
        parsed.alert_any_change,
        alias=parsed.alias,
    )
    if parsed.refresh_hours != previous_refresh and updated.last_checked_at is not None:
        state.db.postpone_item(
            item.id, state.monitor.next_check_for(updated, updated.last_checked_at)
        )
    return _flash_redirect(
        request, f"/items/{item.id}", "success", "Ajustes del artículo guardados."
    )


# --- búsquedas -------------------------------------------------------------


def _ebay_configured(db) -> bool:
    """True si hay App ID y Cert ID guardados."""
    return bool(db.get_setting(SETTING_EBAY_APP_ID) and db.get_setting(SETTING_EBAY_CERT_ID))


def _source_name(source_id: str) -> str:
    try:
        return get_source(source_id).name
    except KeyError:
        try:
            return get_store(source_id).name
        except KeyError:
            return source_id


# --- ajustes ---------------------------------------------------------------


def _blocked_sellers(db) -> list[dict]:
    """Vendedores bloqueados con su tienda y su ámbito, para la tabla."""
    rows: list[dict] = []
    for blocked in db.list_blocked_sellers():
        search = db.get_search(blocked.search_id) if blocked.search_id else None
        rows.append(
            {
                "id": blocked.id,
                "store_name": _source_name(blocked.source_id),
                "seller": blocked.seller,
                "scope": f"«{search.query_text}»" if search else "Toda la tienda",
                "is_search": search is not None,
            }
        )
    return rows


def _tunnel_data(request: Request, overrides: dict) -> dict:
    """Datos del túnel para la sección de Ajustes."""
    tunnel = request.app.state.tunnel
    settings = tunnel.settings()
    public_key = tunnel.public_key()
    return {
        "tunnel_enabled": overrides.get("tunnel_enabled", settings.enabled),
        "tunnel_name": overrides.get("tunnel_name", settings.name),
        "tunnel_host": overrides.get("tunnel_host", settings.host),
        "tunnel_port": overrides.get("tunnel_port", settings.port),
        "tunnel_user": overrides.get("tunnel_user", settings.user),
        "tunnel_status": tunnel.status(),
        "tunnel_public_key": public_key,
        "tunnel_authorized_key": (
            'restrict,port-forwarding,command="/usr/sbin/nologin" ' + public_key
        ),
        "tunnel_pending": fingerprints(settings.pending_hosts),
        "tunnel_pending_text": settings.pending_hosts,
        "tunnel_known": fingerprints(settings.known_hosts),
        "tunnel_has_known": bool(settings.known_hosts.strip()),
    }


def _settings_data(request: Request, *, overrides: dict | None = None, errors: dict | None = None) -> dict:
    db = request.app.state.db
    overrides = overrides or {}
    data = {
        "ebay_app_id": db.get_setting(SETTING_EBAY_APP_ID) or "",
        "ebay_configured": _ebay_configured(db),
        "discogs_configured": bool(db.get_setting(SETTING_DISCOGS_TOKEN)),
        "blocked_sellers": _blocked_sellers(db),
        "errors": errors or {},
    }
    endpoint = request.app.state.config.ebay_deletion_endpoint
    if endpoint:
        data["ebay_deletion_endpoint"] = endpoint
        data["ebay_deletion_token"] = verification_token(db)
    data.update(_tunnel_data(request, overrides))
    return data


def _render_settings(
    request: Request, user, *, status: int = 200, overrides: dict | None = None, errors: dict | None = None
) -> Response:
    context = _header_context(request, user, "settings")
    context.update(_settings_data(request, overrides=overrides, errors=errors))
    return _render(request, "settings.html", context, status=status)


@router.get("/settings")
def settings_page(request: Request) -> Response:
    user = _guard(request)
    if isinstance(user, Response):
        return user
    return _render_settings(request, user)


@router.post("/settings/checks")
def save_checks(request: Request, default_refresh_hours: str = Form("")) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    state = request.app.state
    config = state.config
    try:
        hours = views.parse_refresh_hours(
            default_refresh_hours, config.min_refresh_hours, config.max_refresh_hours
        )
    except ValueError:
        hours = None
    if hours is None:
        return _render_settings(
            request,
            user,
            status=422,
            errors={
                "default_refresh_hours": (
                    f"Escribe un número entero de horas entre "
                    f"{config.min_refresh_hours} y {config.max_refresh_hours}."
                )
            },
        )
    state.db.set_setting(SETTING_DEFAULT_REFRESH_HOURS, str(hours))
    return _flash_redirect(
        request, "/settings#h-checks", "success", f"Refresco por defecto: {hours} h."
    )


@router.post("/settings/ebay")
def save_ebay(
    request: Request,
    ebay_app_id: str = Form(""),
    ebay_cert_id: str = Form(""),
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    state = request.app.state
    app_id = ebay_app_id.strip()
    state.db.set_setting(SETTING_EBAY_APP_ID, app_id or None)
    cert = re.sub(r"\s+", "", ebay_cert_id)
    if cert:
        state.db.set_setting(SETTING_EBAY_CERT_ID, cert)
    state.ebay_auth.invalidate()
    return _flash_redirect(
        request, "/settings#h-ebay", "success", "Credenciales de eBay guardadas."
    )


@router.post("/settings/discogs")
def save_discogs(request: Request, discogs_token: str = Form("")) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    state = request.app.state
    token = re.sub(r"\s+", "", discogs_token)
    if token:
        state.db.set_setting(SETTING_DISCOGS_TOKEN, token)
        message = "Token de Discogs guardado."
    else:
        message = "Campo vacío: se conserva el token de Discogs que hubiera."
    state.discogs_auth.invalidate()
    return _flash_redirect(request, "/settings#h-discogs", "success", message)


@router.post("/settings/tunnel")
def save_tunnel(
    request: Request,
    tunnel_enabled: str = Form(""),
    tunnel_name: str = Form(""),
    tunnel_host: str = Form(""),
    tunnel_port: str = Form(""),
    tunnel_user: str = Form(""),
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    state = request.app.state
    enabled = bool(tunnel_enabled.strip())
    if (
        not enabled
        and not tunnel_name.strip()
        and not tunnel_host.strip()
        and not tunnel_port.strip()
        and not tunnel_user.strip()
    ):
        state.tunnel.save(
            enabled=False, name="", host="", port=DEFAULT_PORT, user=""
        )
    else:
        values, errors = parse_form(
            tunnel_name,
            tunnel_host,
            tunnel_port,
            tunnel_user,
            set(state.config.proxies),
        )
        if errors:
            return _render_settings(
                request,
                user,
                status=422,
                overrides={
                    "tunnel_enabled": enabled,
                    "tunnel_name": tunnel_name,
                    "tunnel_host": tunnel_host,
                    "tunnel_port": tunnel_port,
                    "tunnel_user": tunnel_user,
                },
                errors=errors,
            )
        state.tunnel.save(
            enabled=enabled,
            name=values["tunnel_name"],
            host=values["tunnel_host"],
            port=values["tunnel_port"],
            user=values["tunnel_user"],
        )
    saved = state.tunnel.settings()
    if saved.host and not saved.known_hosts and not state.tunnel.scan_host():
        return _flash_redirect(
            request,
            "/settings#h-tunnel",
            "error",
            "Ajustes guardados, pero no se pudo leer la huella del servidor. "
            "El motivo está en Actividad.",
        )
    return _flash_redirect(
        request, "/settings#h-tunnel", "success", "Ajustes del túnel guardados."
    )


@router.post("/settings/tunnel/scan")
def scan_tunnel(request: Request) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    if request.app.state.tunnel.scan_host():
        return _flash_redirect(
            request,
            "/settings#h-tunnel",
            "success",
            "Huella leída: compruébala antes de aceptarla.",
        )
    return _flash_redirect(
        request,
        "/settings#h-tunnel",
        "error",
        "No se pudo leer la huella del servidor. El motivo está en Actividad.",
    )


@router.post("/settings/tunnel/trust")
def trust_tunnel(request: Request, pending: str = Form("")) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    if request.app.state.tunnel.trust(pending):
        return _flash_redirect(
            request, "/settings#h-tunnel", "success", "Huella aceptada."
        )
    return _flash_redirect(
        request,
        "/settings#h-tunnel",
        "error",
        "La huella no coincide con la pendiente: vuelve a leerla.",
    )


@router.post("/settings/tunnel/key")
def renew_tunnel_key(request: Request) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    request.app.state.tunnel.renew_key()
    return _flash_redirect(
        request, "/settings#h-tunnel", "success", "Clave nueva creada."
    )


@router.post("/settings/blocked-sellers/{blocked_id}/delete")
def remove_blocked_seller(request: Request, blocked_id: str) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    identifier = _parse_id(blocked_id)
    if identifier is None:
        return _render_not_found(request, user, "Ese vendedor no existe")
    request.app.state.db.remove_blocked_seller(identifier)
    return _flash_redirect(
        request, "/settings#h-blocked", "success", "Vendedor desbloqueado."
    )


@router.post("/settings/password")
def change_password(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    new_password_repeat: str = Form(""),
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    state = request.app.state
    errors: dict[str, str] = {}
    if not verify_password(user.password_hash, current_password):
        errors["current_password"] = "La contraseña actual no es correcta."
    if len(new_password) < 8:
        errors["new_password"] = "La contraseña necesita 8 caracteres o más."
    if new_password != new_password_repeat:
        errors["new_password_repeat"] = "Las contraseñas no coinciden."
    if errors:
        return _render_settings(request, user, status=422, errors=errors)
    state.db.set_password_hash(user.id, hash_password(new_password))
    # Todas las sesiones de este usuario quedan cerradas (también esta).
    response = _flash_redirect(
        request,
        "/login",
        "success",
        "Contraseña cambiada. Se han cerrado todas las sesiones: entra con la nueva.",
    )
    response.delete_cookie(SESSION_COOKIE, secure=_is_https(request))
    return response


# --- actividad -------------------------------------------------------------


def _event_view(db, event) -> dict:
    store_name = ""
    if event.store_id:
        try:
            store_name = get_store(event.store_id).name
        except KeyError:
            store_name = event.store_id
    item_title = None
    if event.item_id is not None:
        item = db.get_item(event.item_id)
        item_title = item.display_name if item is not None else "Artículo borrado"
    return {"event": event, "store_name": store_name, "item_title": item_title}


@router.get("/activity")
def activity(request: Request) -> Response:
    user = _guard(request)
    if isinstance(user, Response):
        return user
    state = request.app.state
    db = state.db
    level = request.query_params.get("level")
    if level not in EVENT_LEVELS:
        level = None
    events = db.list_events(level, EVENTS_LIMIT)
    counts = db.count_events()
    days = [
        {
            "title": group.title,
            "events": [_event_view(db, event) for event in group.events],
        }
        for group in views.group_events(events, state.tz, state.clock())
    ]
    context = _header_context(request, user, "activity")
    context.update(
        {
            "level": level,
            "level_name": LEVEL_NAMES.get(level, "") if level else "",
            "days": days,
            "more": len(events) == EVENTS_LIMIT,
            "counts": {
                "all": sum(counts.values()),
                "info": counts.get("info", 0),
                "warning": counts.get("warning", 0),
                "error": counts.get("error", 0),
            },
        }
    )
    return _render(request, "activity.html", context)


@router.get("/about")
def about(request: Request) -> Response:
    user = _guard(request)
    if isinstance(user, Response):
        return user
    context = _header_context(request, user, "about") | {
        "version": __version__,
        "synopsis": SINOPSIS_PROGRAMA,
        "repository_url": REPOSITORY_URL,
    }
    return _render(request, "about.html", context)
