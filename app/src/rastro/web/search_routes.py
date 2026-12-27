"""Rutas del portal para las búsquedas guardadas."""

from datetime import datetime

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, Response
from markupsafe import Markup

from rastro import timefmt
from rastro.chart import weekly_bars_svg
from rastro.db import DuplicateItem, widens_price_range
from rastro.fetcher import AuthMissing, NetworkError
from rastro.searches import all_sources, get_source
from rastro.searches.base import (
    SearchQuery,
    parse_excluded_words,
    price_in_range,
    title_has_excluded,
)
from rastro.stores import find_store
from rastro.stores.base import Blocked, StoreError, UnsupportedUrl
from rastro.web import views
from rastro.web.routes import (
    _ad_context,
    _ad_row,
    _apply_reorder,
    _ebay_configured,
    _flash_cookie,
    _flash_redirect,
    _free_route,
    _guard,
    _header_context,
    _is_paused,
    _merged_store_state,
    _panel_store,
    _parse_id,
    _read_and_add_item,
    _read_error,
    _render,
    _render_not_found,
    _reject_origin,
    _reorder_error,
    _see_other,
)
from rastro.web.views import Flash

router = APIRouter()

# Semanas que cubre el gráfico «Encontrados por semana» del detalle.
WEEKLY_CHART_WEEKS = 8

# Ámbitos admitidos al bloquear un vendedor.
SELLER_SCOPES = ("search", "store")

# Ajustes de casilla que guarda POST /searches/{id}/quick (el refresco va aparte).
QUICK_FLAG_FIELDS = ("suppress_relists", "active")
QUICK_SAVED = "Guardado"


def _search_sources(db) -> list[dict]:
    """Tiendas de búsqueda con su nombre y si están configuradas."""
    return [
        {
            "id": source.id,
            "name": source.name,
            "configured": source.id != "ebay" or _ebay_configured(db),
        }
        for source in all_sources()
    ]


def _search_from_path(request: Request, raw_id: str):
    """Búsqueda de la ruta, o None si el id no es numérico o no existe."""
    search_id = _parse_id(raw_id)
    return request.app.state.db.get_search(search_id) if search_id is not None else None


def _search_row(request: Request, search, now: datetime, unseen: int) -> dict:
    state = request.app.state
    source = get_source(search.source_id)
    configured = source.id != "ebay" or _ebay_configured(state.db)
    paused = _is_paused(
        _merged_store_state(state.db, state.routes, search.source_id, now), now
    )
    checked_iso = checked_title = checked_relative = ""
    if search.last_checked_at is not None:
        checked_iso = search.last_checked_at.isoformat()
        checked_title = timefmt.date_time(search.last_checked_at, state.tz)
        checked_relative = timefmt.relative_past(search.last_checked_at, now)
    return {
        "search": search,
        "source_name": source.name,
        "state": views.search_state(search, paused, configured=configured),
        "unseen": unseen,
        "filters": views.search_filters_text(search),
        "checked_iso": checked_iso,
        "checked_title": checked_title,
        "checked_relative": checked_relative,
        "next_iso": search.next_check_at.isoformat(),
        "next_title": timefmt.date_time(search.next_check_at, state.tz),
        "next_relative": timefmt.relative_future(search.next_check_at, now),
    }


def _searches_by_source(request: Request, now: datetime) -> list[dict]:
    """Búsquedas agrupadas por tienda, en el orden del registro y sin tiendas vacías."""
    state = request.app.state
    unseen = state.db.count_unseen_by_search()
    rows_by_source: dict[str, list[dict]] = {}
    for search in state.db.list_searches():
        rows_by_source.setdefault(search.source_id, []).append(
            _search_row(request, search, now, unseen.get(search.id, 0))
        )
    stores = []
    for source in all_sources():
        if source.id not in rows_by_source:
            continue
        rows = rows_by_source[source.id]
        store = _panel_store(source, rows, state.db, state.routes, now, state.tz)
        store["all_suppress_relists"] = all(row["search"].suppress_relists for row in rows)
        stores.append(store)
    return stores


def _render_searches(request: Request, user, *, status: int = 200) -> Response:
    state = request.app.state
    now = state.clock()
    context = _header_context(request, user, "searches")
    context.update(
        {
            "sources_with_searches": _searches_by_source(request, now),
            "default_search_refresh": state.config.default_search_refresh_hours,
            "min_search_refresh": state.config.min_search_refresh_hours,
            "max_search_refresh": state.config.max_refresh_hours,
        }
    )
    return _render(request, "searches.html", context, status=status)


def _render_search_new(
    request: Request,
    user,
    *,
    status: int = 200,
    errors: dict | None = None,
    form: dict | None = None,
    preview: list | None = None,
    preview_source: str = "",
) -> Response:
    state = request.app.state
    context = _header_context(request, user, "search_new")
    context.update(
        {
            "sources": _search_sources(state.db),
            "ebay_configured": _ebay_configured(state.db),
            "errors": errors or {},
            "form": form or {},
            "preview": preview,
            "preview_source": preview_source,
            "default_search_refresh": state.config.default_search_refresh_hours,
            "min_search_refresh": state.config.min_search_refresh_hours,
            "max_search_refresh": state.config.max_refresh_hours,
            "relist_window_days": state.config.relist_window_days,
        }
    )
    return _render(request, "search_new.html", context, status=status)


def _auction_text(entry, tz) -> str:
    """«Subasta · termina 17/10 19:28» si toca, o vacío."""
    ends_at = entry.auction_ends_at
    if not entry.is_auction or ends_at is None:
        return ""
    return f"Subasta · termina {ends_at.astimezone(tz):%d/%m %H:%M}"


def _preview_rows(page, query, excluded, tz) -> list[dict]:
    """Resultados de la vista previa marcando los que los filtros descartarían."""
    rows: list[dict] = []
    for listing in page.listings:
        kept = price_in_range(listing.price_cents, query) and not title_has_excluded(
            listing.title, excluded
        )
        rows.append(
            {
                "listing": listing,
                "kept": kept,
                "price_text": views.price_text(listing.price_cents),
                "auction_text": _auction_text(listing, tz),
            }
        )
    return rows


def _search_ad_candidate(request: Request, search, db):
    """Resultado del parámetro `ad` si es de esa búsqueda; si no, None."""
    raw = request.query_params.get("ad")
    result_id = _parse_id(raw) if raw is not None else None
    if result_id is None:
        return None
    result = db.get_search_result(result_id)
    if result is None or result.search_id != search.id:
        return None
    return result


def _search_detail_context(
    request: Request,
    search,
    *,
    editing: bool | None = None,
    errors: dict | None = None,
    form: dict | None = None,
) -> dict:
    state = request.app.state
    db = state.db
    now = state.clock()
    tz = state.tz
    source = get_source(search.source_id)
    paused = _is_paused(
        _merged_store_state(db, state.routes, search.source_id, now), now
    )
    configured = source.id != "ebay" or _ebay_configured(db)
    query = SearchQuery(
        text=search.query_text,
        min_price_cents=search.min_price_cents,
        max_price_cents=search.max_price_cents,
        category=search.category,
    )
    checked = (
        timefmt.relative_past(search.last_checked_at, now)
        if search.last_checked_at is not None
        else "sin comprobar"
    )
    ad_candidate = _search_ad_candidate(request, search, db)
    if ad_candidate is not None:
        db.mark_result_seen(ad_candidate.id, now)
    results = db.list_search_results(search.id)
    selected = ad_candidate if ad_candidate is not None else (results[0] if results else None)
    selected_id = selected.id if selected is not None else None
    rows_by_id = {
        result.id: _ad_row(
            request,
            result,
            search=search,
            page="search",
            current_id=selected_id,
        )
        for result in results
    }
    days = [
        {"title": group["title"], "ads": [rows_by_id[r.id] for r in group["ads"]]}
        for group in views.group_by_day(results, tz, now)
    ]
    if editing is None:
        editing = request.query_params.get("edit") == "1"
    return {
        "search": search,
        "source": source,
        "store_name": source.name,
        "state": views.search_state(search, paused, configured=configured),
        "unseen": db.count_unseen_by_search().get(search.id, 0),
        "filters": views.search_filters_text(search),
        "open_url": source.web_url(query),
        "days": days,
        "ad": (
            None
            if selected is None
            else _ad_context(
                request,
                selected,
                back="search",
                close_url=f"/searches/{search.id}",
                search=search,
            )
        ),
        "pane_open": ad_candidate is not None,
        "editing": editing,
        "max_result_id": max((result.id for result in results), default=0),
        "current_search_id": search.id,
        "weekly": Markup(
            weekly_bars_svg(
                db.weekly_new_counts(search.id, weeks=WEEKLY_CHART_WEEKS, now=now)
            )
        ),
        "checked_relative": checked,
        "checked_title": (
            timefmt.date_time(search.last_checked_at, tz)
            if search.last_checked_at is not None
            else ""
        ),
        "next_relative": timefmt.relative_future(search.next_check_at, now),
        "next_title": timefmt.date_time(search.next_check_at, tz),
        "form": views.search_form(search) if form is None else form,
        "errors": errors or {},
        "min_search_refresh": state.config.min_search_refresh_hours,
        "default_search_refresh": state.config.default_search_refresh_hours,
        "relist_window_days": state.config.relist_window_days,
    }


def _render_search_detail(
    request: Request,
    user,
    search,
    *,
    status: int = 200,
    errors: dict | None = None,
    form: dict | None = None,
    editing: bool | None = None,
) -> Response:
    # El detalle va primero: puede marcar un anuncio como visto y el menú cuenta los que quedan.
    detail = _search_detail_context(request, search, editing=editing, errors=errors, form=form)
    context = _header_context(request, user, "search")
    context.update(detail)
    return _render(request, "search.html", context, status=status)


def _search_form_values(
    source_id="",
    query_text="",
    min_price="",
    max_price="",
    category="",
    excluded_words="",
    refresh_hours="",
    suppress_relists=False,
) -> dict:
    return {
        "source_id": source_id,
        "query_text": query_text,
        "min_price": min_price,
        "max_price": max_price,
        "category": category,
        "excluded_words": excluded_words,
        "refresh_hours": refresh_hours,
        "suppress_relists": suppress_relists,
    }


@router.get("/searches")
def searches_page(request: Request) -> Response:
    user = _guard(request)
    if isinstance(user, Response):
        return user
    return _render_searches(request, user)


@router.get("/searches/new")
def search_new_page(request: Request) -> Response:
    user = _guard(request)
    if isinstance(user, Response):
        return user
    return _render_search_new(request, user)


@router.post("/searches")
def add_search(
    request: Request,
    source_id: str = Form(""),
    query_text: str = Form(""),
    min_price: str = Form(""),
    max_price: str = Form(""),
    category: str = Form(""),
    excluded_words: str = Form(""),
    refresh_hours: str = Form(""),
    suppress_relists: str = Form(""),
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    state = request.app.state
    form = _search_form_values(
        source_id,
        query_text,
        min_price,
        max_price,
        category,
        excluded_words,
        refresh_hours,
        bool(suppress_relists),
    )
    parsed = views.parse_search_form(
        [source.id for source in all_sources()],
        source_id,
        query_text,
        min_price,
        max_price,
        category,
        excluded_words,
        refresh_hours,
        min_hours=state.config.min_search_refresh_hours,
        max_hours=state.config.max_refresh_hours,
    )
    if parsed.errors:
        return _render_search_new(request, user, status=422, errors=parsed.errors, form=form)
    now = state.clock()
    try:
        search = state.db.add_search(
            parsed.source_id,
            parsed.query_text,
            min_price_cents=parsed.min_price_cents,
            max_price_cents=parsed.max_price_cents,
            category=parsed.category,
            excluded_words=parsed.excluded_words,
            refresh_hours=parsed.refresh_hours,
            next_check_at=now,
            now=now,
            suppress_relists=form["suppress_relists"],
        )
    except ValueError as exc:
        return _render_search_new(
            request, user, status=422, errors={"query_text": str(exc)}, form=form
        )
    return _flash_redirect(
        request, f"/searches/{search.id}", "success", "Búsqueda guardada."
    )


def _quick_error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"ok": False, "error": message}, status_code=status)


def _quick_flag(value: str) -> bool | None:
    """«1» es verdadero y «0» falso; cualquier otra cosa es None."""
    return {"1": True, "0": False}.get(value)


@router.post("/searches/quick-source")
def quick_source(
    request: Request, source_id: str = Form(""), value: str = Form("")
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    if isinstance(_guard(request), Response):
        return _quick_error("Sesión no iniciada: vuelve a entrar.", 401)
    db = request.app.state.db
    if source_id not in [source["id"] for source in _search_sources(db)]:
        return _quick_error("Esa tienda no existe.", 404)
    flag = _quick_flag(value)
    if flag is None:
        return _quick_error("El valor debe ser 1 o 0.", 422)
    if db.set_source_suppress_relists(source_id, flag) == 0:
        return _quick_error("Esa tienda no tiene búsquedas.", 404)
    return JSONResponse({"ok": True, "message": QUICK_SAVED})


@router.post("/searches/reorder")
def reorder_searches(
    request: Request, source_id: str = Form(""), ids: str = Form("")
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    if isinstance(_guard(request), Response):
        return _reorder_error("Sesión no iniciada: vuelve a entrar.", 401)
    db = request.app.state.db
    if source_id not in [source["id"] for source in _search_sources(db)]:
        return _reorder_error("Esa tienda no existe.", 404)
    return _apply_reorder(db.reorder_searches, source_id, ids)


def _quick_row_html(request: Request, search_id: int) -> str:
    """Fila de la lista ya repintada, para sustituirla tras cambiar «Activa»."""
    state = request.app.state
    search = state.db.get_search(search_id)
    if search is None:
        raise KeyError(f"Búsqueda {search_id} no existe")
    context = {
        "row": _search_row(
            request,
            search,
            state.clock(),
            state.db.count_unseen_by_search().get(search.id, 0),
        ),
        "default_search_refresh": state.config.default_search_refresh_hours,
        "min_search_refresh": state.config.min_search_refresh_hours,
        "max_search_refresh": state.config.max_refresh_hours,
    }
    return state.templates.get_template("_search_row.html").render(context)


@router.post("/searches/preview")
async def preview_search(
    request: Request,
    source_id: str = Form(""),
    query_text: str = Form(""),
    min_price: str = Form(""),
    max_price: str = Form(""),
    category: str = Form(""),
    excluded_words: str = Form(""),
    suppress_relists: str = Form(""),
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    state = request.app.state
    form = _search_form_values(
        source_id,
        query_text,
        min_price,
        max_price,
        category,
        excluded_words,
        suppress_relists=bool(suppress_relists),
    )
    parsed = views.parse_search_form(
        [source.id for source in all_sources()],
        source_id,
        query_text,
        min_price,
        max_price,
        category,
        excluded_words,
        "",
        min_hours=state.config.min_search_refresh_hours,
        max_hours=state.config.max_refresh_hours,
    )
    relevant = {
        key: value
        for key, value in parsed.errors.items()
        if key in ("source_id", "query_text", "min_price", "max_price")
    }
    if relevant:
        return _render_search_new(request, user, status=422, errors=relevant, form=form)
    query = SearchQuery(
        text=parsed.query_text,
        min_price_cents=parsed.min_price_cents,
        max_price_cents=parsed.max_price_cents,
        category=parsed.category,
    )
    try:
        page = await state.watcher.preview(parsed.source_id, query)
    except (StoreError, NetworkError, AuthMissing, RuntimeError) as exc:
        return _flash_redirect(request, "/searches/new", "error", str(exc))
    source = get_source(parsed.source_id)
    rows = _preview_rows(page, query, parse_excluded_words(parsed.excluded_words), state.tz)
    return _render_search_new(
        request, user, form=form, preview=rows, preview_source=source.name
    )


@router.get("/searches/{search_id}")
def search_detail(request: Request, search_id: str) -> Response:
    user = _guard(request)
    if isinstance(user, Response):
        return user
    search = _search_from_path(request, search_id)
    if search is None:
        return _render_not_found(request, user, "Esa búsqueda no existe")
    return _render_search_detail(request, user, search)


@router.post("/searches/{search_id}/settings")
def update_search_settings(
    request: Request,
    search_id: str,
    query_text: str = Form(""),
    min_price: str = Form(""),
    max_price: str = Form(""),
    category: str = Form(""),
    excluded_words: str = Form(""),
    refresh_hours: str = Form(""),
    suppress_relists: str = Form(""),
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    search = _search_from_path(request, search_id)
    if search is None:
        return _render_not_found(request, user, "Esa búsqueda no existe")
    state = request.app.state
    form = {
        "query_text": query_text,
        "min_price": min_price,
        "max_price": max_price,
        "category": category,
        "excluded_words": excluded_words,
        "refresh_hours": refresh_hours,
        "suppress_relists": bool(suppress_relists),
    }
    parsed = views.parse_search_settings(
        query_text,
        min_price,
        max_price,
        category,
        excluded_words,
        refresh_hours,
        min_hours=state.config.min_search_refresh_hours,
        max_hours=state.config.max_refresh_hours,
    )
    if parsed.errors:
        return _render_search_detail(
            request, user, search, status=422, errors=parsed.errors, form=form, editing=True
        )
    try:
        hidden = state.db.update_search(
            search.id,
            query_text=parsed.query_text,
            min_price_cents=parsed.min_price_cents,
            max_price_cents=parsed.max_price_cents,
            category=parsed.category,
            excluded_words=parsed.excluded_words,
            refresh_hours=parsed.refresh_hours,
            now=state.clock(),
            suppress_relists=form["suppress_relists"],
        )
    except ValueError as exc:
        return _render_search_detail(
            request,
            user,
            search,
            status=422,
            errors={"general": str(exc)},
            form=form,
            editing=True,
        )
    reset_baseline = (
        parsed.query_text != search.query_text
        or parsed.category != search.category
        or widens_price_range(
            search.min_price_cents,
            search.max_price_cents,
            parsed.min_price_cents,
            parsed.max_price_cents,
        )
    )
    if reset_baseline:
        message = "Búsqueda actualizada. La próxima pasada fija un nuevo punto de partida."
    else:
        message = "Búsqueda actualizada."
    if hidden == 1:
        message += " 1 resultado oculto por las palabras excluidas."
    elif hidden > 1:
        message += f" {hidden} resultados ocultos por las palabras excluidas."
    return _flash_redirect(request, f"/searches/{search.id}", "success", message)


@router.post("/searches/{search_id}/quick")
def quick_search(
    request: Request, search_id: str, field: str = Form(""), value: str = Form("")
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    if isinstance(_guard(request), Response):
        return _quick_error("Sesión no iniciada: vuelve a entrar.", 401)
    search = _search_from_path(request, search_id)
    if search is None:
        return _quick_error("Esa búsqueda no existe.", 404)
    try:
        return _apply_quick(request, search.id, field, value)
    except KeyError:
        return _quick_error("Esa búsqueda no existe.", 404)


def _apply_quick(request: Request, search_id: int, field: str, value: str) -> JSONResponse:
    """Guarda un ajuste rápido; KeyError si la búsqueda desaparece entre medias."""
    state = request.app.state
    reply: dict = {"ok": True, "message": QUICK_SAVED}
    if field == "refresh_hours":
        hours, error = views.parse_search_refresh(
            value,
            state.config.min_search_refresh_hours,
            state.config.max_refresh_hours,
        )
        if error is not None:
            return _quick_error(error, 422)
        state.db.set_search_refresh_hours(search_id, hours)
        return JSONResponse(reply)
    if field not in QUICK_FLAG_FIELDS:
        return _quick_error("Ajuste desconocido.", 422)
    flag = _quick_flag(value)
    if flag is None:
        return _quick_error("El valor debe ser 1 o 0.", 422)
    if field == "active":
        state.db.set_search_active(search_id, flag)
        reply["row_html"] = _quick_row_html(request, search_id)
    else:
        state.db.set_search_suppress_relists(search_id, flag)
    return JSONResponse(reply)


@router.post("/searches/{search_id}/check")
def check_search(request: Request, search_id: str) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    search = _search_from_path(request, search_id)
    if search is None:
        return _render_not_found(request, user, "Esa búsqueda no existe")
    if not search.active:
        return _flash_redirect(
            request,
            f"/searches/{search.id}",
            "info",
            "La búsqueda está pausada: actívala para comprobarla.",
        )
    state = request.app.state
    now = state.clock()
    paused = _is_paused(
        _merged_store_state(state.db, state.routes, search.source_id, now), now
    )
    if paused:
        local = _merged_store_state(
            state.db, state.routes, search.source_id, now
        ).blocked_until.astimezone(state.tz)
        return _flash_redirect(
            request,
            f"/searches/{search.id}",
            "info",
            f"{get_source(search.source_id).name} está en pausa hasta las {local:%H:%M}.",
        )
    state.db.postpone_search(search.id, now)
    state.monitor.wake()
    return _flash_redirect(
        request,
        f"/searches/{search.id}",
        "info",
        "Comprobación en cola. Los resultados aparecerán en unos segundos; recarga la página.",
    )


@router.post("/searches/{search_id}/toggle")
def toggle_search(request: Request, search_id: str) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    search = _search_from_path(request, search_id)
    if search is None:
        return _render_not_found(request, user, "Esa búsqueda no existe")
    state = request.app.state
    state.db.set_search_active(search.id, not search.active)
    text = "Búsqueda reactivada." if not search.active else "Búsqueda pausada."
    return _flash_redirect(request, f"/searches/{search.id}", "success", text)


@router.post("/searches/{search_id}/delete")
def delete_search(request: Request, search_id: str) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    search = _search_from_path(request, search_id)
    if search is None:
        return _render_not_found(request, user, "Esa búsqueda no existe")
    state = request.app.state
    state.db.delete_search(search.id)
    return _flash_redirect(
        request, "/searches", "success", f"Búsqueda «{search.query_text}» borrada."
    )


@router.post("/searches/{search_id}/results/{result_id}/watch")
async def watch_result(
    request: Request, search_id: str, result_id: str, back: str = Form("")
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    user = _guard(request)
    if isinstance(user, Response):
        return user
    search = _search_from_path(request, search_id)
    if search is None:
        return _render_not_found(request, user, "Esa búsqueda no existe")
    state = request.app.state
    result = _result_from_path(state.db, result_id, search.id)
    if result is None:
        return _render_not_found(request, user, "Ese resultado no existe")
    back = f"/?ad={result.id}" if back == "home" else f"/searches/{search.id}?ad={result.id}"
    try:
        store = find_store(result.url)
        canonical = store.canonical_url(result.url)
    except (UnsupportedUrl, ValueError):
        return _flash_redirect(
            request, back, "error", "Ese resultado no se puede vigilar: su enlace no es una ficha."
        )
    existing = state.db.get_item_by_url(canonical)
    if existing is not None:
        return _flash_cookie(
            request,
            _see_other(back),
            Flash(
                "info",
                "Ya sigues este anuncio.",
                link_href=f"/items/{existing.id}",
                link_text="Ver ficha",
            ),
        )
    now = state.clock()
    store_state = _merged_store_state(state.db, state.routes, store.id, now)
    if _is_paused(store_state, now):
        state.db.add_item(store.id, canonical, canonical, None, now, now)
        return _flash_redirect(
            request,
            back,
            "info",
            f"Añadido. {store.name} está en pausa; la primera lectura se hará después.",
        )
    route = _free_route(state, store.id, now)
    if route is None:
        return _flash_redirect(request, back, "error", _read_error(Blocked("sin ruta libre")))
    try:
        item, snapshot, error = await _read_and_add_item(request, store, canonical, route)
    except DuplicateItem:
        return _flash_redirect(request, back, "info", "Ya sigues este anuncio.")
    if item is None:
        return _flash_redirect(request, back, "error", error)
    return _flash_redirect(
        request, back, "success", f"Añadido: «{snapshot.title}». Se vigilará su precio."
    )


@router.post("/searches/{search_id}/results/{result_id}/block-seller")
def block_seller(
    request: Request,
    search_id: str,
    result_id: str,
    scope: str = Form("search"),
    back: str = Form(""),
) -> Response:
    rejected = _reject_origin(request)
    if rejected is not None:
        return rejected
    if scope not in SELLER_SCOPES:
        return Response(
            "El ámbito debe ser «search» o «store».",
            status_code=400,
            media_type="text/plain",
        )
    user = _guard(request)
    if isinstance(user, Response):
        return user
    search = _search_from_path(request, search_id)
    if search is None:
        return _render_not_found(request, user, "Esa búsqueda no existe")
    state = request.app.state
    result = _result_from_path(state.db, result_id, search.id)
    if result is None:
        return _render_not_found(request, user, "Ese resultado no existe")
    back = "/" if back == "home" else f"/searches/{search.id}"
    if not result.seller:
        return _flash_redirect(request, back, "info", "Este resultado no trae vendedor.")
    target = search.id if scope == "search" else None
    try:
        state.db.add_blocked_seller(search.source_id, result.seller, target, state.clock())
    except ValueError as exc:
        return _flash_redirect(request, back, "info", str(exc))
    state.db.add_event(
        "info",
        f"Vendedor bloqueado: {result.seller}",
        state.clock(),
        store_id=search.source_id,
    )
    where = "en esta búsqueda" if target is not None else "en toda la tienda"
    return _flash_redirect(request, back, "success", f"Vendedor «{result.seller}» bloqueado {where}.")


def _result_from_path(db, raw_id: str, search_id: int):
    """Resultado de la ruta si es numérico y pertenece a esa búsqueda."""
    result_id = _parse_id(raw_id)
    if result_id is None:
        return None
    result = db.get_search_result(result_id)
    if result is None or result.search_id != search_id:
        return None
    return result
