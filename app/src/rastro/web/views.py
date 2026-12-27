"""Funciones puras que convierten objetos de `db` en datos para las plantillas."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from rastro import timefmt
from rastro._vendor.webstalker import schedule
from rastro.db import Event, Item, StoreState
from rastro.stores.base import format_eur

MINUS = "\u2212"
NBSP = "\xa0"
STALE_FACTOR = 3
MAX_PRICE_CENTS = 10_000_000 * 100
ALIAS_MAX_LENGTH = 80
ALIAS_ERROR = "El alias admite 80 caracteres como máximo."
_EU_PRICE_RE = re.compile(r"^\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?$|^\d+(?:,\d{1,2})?$")
_DOT_DECIMAL_RE = re.compile(r"^\d+(?:\.\d{1,2})?$")
_DOT_THOUSANDS_RE = re.compile(r"^\d{1,3}(?:\.\d{3})+$")


@dataclass(frozen=True)
class Flash:
    """Mensaje efímero que viaja en una cookie entre dos peticiones."""

    kind: str
    text: str
    link_href: str | None = None
    link_text: str | None = None


@dataclass(frozen=True)
class Delta:
    """Variación de precio lista para pintar en la plantilla."""

    kind: str          # down | up | flat | none
    text: str
    icon: str | None


@dataclass(frozen=True)
class ItemSettingsForm:
    """Resultado de leer y validar el formulario de ajustes de un artículo."""

    alias: str | None
    refresh_hours: int | None
    alert_below_cents: int | None
    alert_above_cents: int | None
    alert_any_change: bool
    errors: dict[str, str]


@dataclass(frozen=True)
class SearchForm:
    """Resultado de leer y validar el formulario de alta de una búsqueda."""

    source_id: str
    query_text: str
    min_price_cents: int | None
    max_price_cents: int | None
    category: str | None
    excluded_words: str
    refresh_hours: int | None
    errors: dict[str, str]


@dataclass(frozen=True)
class SearchSettingsForm:
    """Resultado de leer y validar los filtros de una búsqueda guardada."""

    query_text: str
    min_price_cents: int | None
    max_price_cents: int | None
    category: str | None
    excluded_words: str
    refresh_hours: int | None
    errors: dict[str, str]


@dataclass(frozen=True)
class DayGroup:
    """Eventos de actividad agrupados bajo el título de un día local."""

    title: str
    events: list[Event]


def item_state(item: Item, store_paused: bool) -> str:
    """Estado del artículo según la prioridad de 7.5."""
    if item.last_error:
        return "error"
    if store_paused:
        return "paused"
    if item.last_checked_at is None:
        return "pending"
    if item.last_available is False:
        return "nostock"
    return "ok"


def alert_state(item: Item) -> str:
    """`fired` si algo saltó, `armed` si hay umbral o aviso de cualquier cambio, si no `none`."""
    if item.alert_below_fired or item.alert_above_fired:
        return "fired"
    if (
        item.alert_below_cents is not None
        or item.alert_above_cents is not None
        or item.alert_any_change
    ):
        return "armed"
    return "none"


def price_text(cents: int | None) -> str:
    """Precio formateado o raya cuando no se conoce."""
    return "—" if cents is None else format_eur(cents)


def variation(current_cents: int | None, previous_cents: int | None) -> Delta:
    """Variación entre dos lecturas según los textos de 7.6."""
    if current_cents is None:
        return Delta("none", "", None)
    if previous_cents is None or previous_cents <= 0:
        return Delta("flat", "primera lectura", None)
    difference = current_cents - previous_cents
    if difference == 0:
        return Delta("flat", "sin cambios", "i-equal")
    kind, sign, icon = (
        ("down", MINUS, "i-arrow-down")
        if difference < 0
        else ("up", "+", "i-arrow-up")
    )
    amount = f"{sign}{format_eur(abs(difference))}"
    percent = f"{sign}{abs(difference) * 100 / previous_cents:.1f}".replace(".", ",")
    return Delta(kind, f"{amount} · {percent}{NBSP}%", icon)


def current_variation(current_cents: int | None, priced: Sequence[int]) -> Delta:
    """Variación del precio actual frente a la lectura anterior con precio.

    Si el precio actual se desconoce, muestra el último conocido («último X»).
    """
    if current_cents is not None:
        previous = priced[-2] if len(priced) >= 2 else None
        return variation(current_cents, previous)
    if not priced:
        return Delta("flat", "primera lectura", None)
    return Delta("flat", f"último {format_eur(priced[-1])}", None)


def priced_cents(readings: Sequence) -> list[int]:
    """Precios conocidos en el orden de las lecturas (la más antigua primero)."""
    return [r.price_cents for r in readings if r.price_cents is not None]


def reading_rows(readings: Sequence, tz: ZoneInfo) -> list[dict]:
    """Lecturas de la más reciente a la más antigua, listas para la tabla."""
    rows: list[dict] = []
    previous_price: int | None = None
    for reading in readings:
        delta = variation(reading.price_cents, previous_price)
        if reading.price_cents is not None:
            previous_price = reading.price_cents
        rows.append(
            {
                "reading": reading,
                "delta": delta,
                "price": price_text(reading.price_cents),
                "date_text": timefmt.day_month_time(reading.taken_at, tz),
                "date_iso": reading.taken_at.isoformat(),
                "date_title": timefmt.date_time(reading.taken_at, tz),
            }
        )
    rows.reverse()
    return rows


def recent_price_at(readings: Sequence, price: int | None):
    """Momento de la aparición más reciente de ese precio, o None."""
    if price is None:
        return None
    found = None
    for reading in readings:
        if reading.price_cents == price:
            found = reading.taken_at
    return found


def stats_texts(stats, readings: Sequence, tz: ZoneInfo) -> dict:
    """Mínimo, máximo, media y primera lectura ya formateados."""
    min_at = recent_price_at(readings, stats.min_cents)
    max_at = recent_price_at(readings, stats.max_cents)
    return {
        "min_text": price_text(stats.min_cents),
        "max_text": price_text(stats.max_cents),
        "min_at_text": "—" if min_at is None else timefmt.day_month_year(min_at, tz),
        "max_at_text": "—" if max_at is None else timefmt.day_month_year(max_at, tz),
        "avg_text": price_text(stats.avg_cents),
        "first_text": (
            "—" if stats.first_at is None else timefmt.day_month_year(stats.first_at, tz)
        ),
    }


def item_settings_form(item: Item) -> dict:
    """Valores del formulario de ajustes del artículo, sin símbolo ni miles."""
    return {
        "alias": item.alias or "",
        "refresh_hours": "" if item.refresh_hours is None else str(item.refresh_hours),
        "alert_below": (
            "" if item.alert_below_cents is None
            else format_price_input(item.alert_below_cents)
        ),
        "alert_above": (
            "" if item.alert_above_cents is None
            else format_price_input(item.alert_above_cents)
        ),
        "alert_any_change": item.alert_any_change,
    }


def format_price_input(cents: int) -> str:
    """Céntimos al texto del formulario: «199,90», sin símbolo ni miles."""
    whole, fraction = divmod(abs(cents), 100)
    return f"{whole},{fraction:02d}"


def parse_price_input(text: str) -> int | None:
    """Precio escrito a mano a céntimos; vacío es None, texto inválido lanza."""
    cleaned = re.sub(r"\s+", "", text.replace("€", ""))
    if not cleaned:
        return None
    value = _price_decimal(cleaned)
    cents = int((value * 100).to_integral_value(rounding=ROUND_HALF_UP))
    if cents <= 0 or cents > MAX_PRICE_CENTS:
        raise ValueError(f"Precio no válido: {text!r}")
    return cents


def _price_decimal(cleaned: str) -> Decimal:
    if "," in cleaned:
        if not _EU_PRICE_RE.match(cleaned):
            raise ValueError(f"Precio no reconocido: {cleaned!r}")
        return Decimal(cleaned.replace(".", "").replace(",", "."))
    if "." in cleaned:
        if _DOT_DECIMAL_RE.match(cleaned):
            return Decimal(cleaned)
        if _DOT_THOUSANDS_RE.match(cleaned):
            return Decimal(cleaned.replace(".", ""))
        raise ValueError(f"Precio no reconocido: {cleaned!r}")
    if not cleaned.isdigit():
        raise ValueError(f"Precio no reconocido: {cleaned!r}")
    return Decimal(cleaned)


def parse_refresh_hours(text: str, min_hours: int, max_hours: int) -> int | None:
    """Horas del formulario; vacío es None, fuera de rango lanza."""
    cleaned = text.strip()
    if not cleaned:
        return None
    try:
        value = int(cleaned)
    except ValueError as exc:
        raise ValueError(f"Horas no válidas: {text!r}") from exc
    if not min_hours <= value <= max_hours:
        raise ValueError(f"Horas fuera de rango: {value}")
    return value


def parse_alias(raw: str) -> tuple[str | None, str | None]:
    """Alias recortado; vacío es None; más de 80 caracteres es error (8.10.7)."""
    text = raw.strip()
    if not text:
        return None, None
    if len(text) > ALIAS_MAX_LENGTH:
        return None, ALIAS_ERROR
    return text, None


def parse_item_settings(
    refresh_raw: str,
    below_raw: str,
    above_raw: str,
    any_change_raw: str,
    min_hours: int,
    max_hours: int,
    *,
    alias_raw: str,
) -> ItemSettingsForm:
    """Lee y valida los campos de los ajustes del artículo."""
    errors: dict[str, str] = {}
    alias, alias_error = parse_alias(alias_raw)
    if alias_error:
        errors["alias"] = alias_error
    refresh = below = above = None
    try:
        refresh = parse_refresh_hours(refresh_raw, min_hours, max_hours)
    except ValueError:
        errors["refresh_hours"] = (
            f"Escribe un número entero de horas entre {min_hours} y {max_hours}."
        )
    try:
        below = parse_price_input(below_raw)
    except ValueError:
        errors["alert_below"] = "Escribe un precio como 199,90."
    try:
        above = parse_price_input(above_raw)
    except ValueError:
        errors["alert_above"] = "Escribe un precio como 199,90."
    if below is not None and above is not None and below >= above:
        errors["alert_below"] = (
            "Tiene que ser menor que el umbral de «Avisar si sube de»."
        )
    return ItemSettingsForm(alias, refresh, below, above, bool(any_change_raw.strip()), errors)


def parse_search_prices(
    min_raw: str, max_raw: str
) -> tuple[int | None, int | None, dict[str, str]]:
    """Precios mínimo y máximo del formulario de búsqueda; vacío es None."""
    errors: dict[str, str] = {}
    low = high = None
    try:
        low = parse_price_input(min_raw)
    except ValueError:
        errors["min_price"] = "Escribe un precio como 199,90."
    try:
        high = parse_price_input(max_raw)
    except ValueError:
        errors["max_price"] = "Escribe un precio como 199,90."
    if low is not None and high is not None and low > high:
        errors["min_price"] = (
            "El precio mínimo es mayor que el máximo: baja el mínimo o sube el máximo."
        )
    return low, high, errors


def parse_search_refresh(
    raw: str, min_hours: int, max_hours: int
) -> tuple[int | None, str | None]:
    """Refresco de una búsqueda; vacío es None (el valor de Ajustes de búsquedas)."""
    try:
        return parse_refresh_hours(raw, min_hours, max_hours), None
    except ValueError:
        return None, f"Escribe un número entero de horas entre {min_hours} y {max_hours}."


def parse_search_form(
    source_ids: Sequence[str],
    source_id: str,
    query_text: str,
    min_raw: str,
    max_raw: str,
    category_raw: str,
    excluded_raw: str,
    refresh_raw: str,
    *,
    min_hours: int,
    max_hours: int,
) -> SearchForm:
    """Lee y valida el formulario de alta de una búsqueda."""
    errors: dict[str, str] = {}
    text = query_text.strip()
    if not text:
        errors["query_text"] = "Escribe qué quieres buscar."
    if source_id not in source_ids:
        errors["source_id"] = "Elige una tienda."
    low, high, price_errors = parse_search_prices(min_raw, max_raw)
    errors.update(price_errors)
    refresh, refresh_error = parse_search_refresh(refresh_raw, min_hours, max_hours)
    if refresh_error:
        errors["refresh_hours"] = refresh_error
    return SearchForm(
        source_id=source_id,
        query_text=text,
        min_price_cents=low,
        max_price_cents=high,
        category=category_raw.strip() or None,
        excluded_words=excluded_raw.strip(),
        refresh_hours=refresh,
        errors=errors,
    )


def parse_search_settings(
    query_text: str,
    min_raw: str,
    max_raw: str,
    category_raw: str,
    excluded_raw: str,
    refresh_raw: str,
    *,
    min_hours: int,
    max_hours: int,
) -> SearchSettingsForm:
    """Lee y valida los filtros de una búsqueda guardada."""
    errors: dict[str, str] = {}
    text = query_text.strip()
    if not text:
        errors["query_text"] = "Escribe qué quieres buscar."
    low, high, price_errors = parse_search_prices(min_raw, max_raw)
    errors.update(price_errors)
    refresh, refresh_error = parse_search_refresh(refresh_raw, min_hours, max_hours)
    if refresh_error:
        errors["refresh_hours"] = refresh_error
    return SearchSettingsForm(
        query_text=text,
        min_price_cents=low,
        max_price_cents=high,
        category=category_raw.strip() or None,
        excluded_words=excluded_raw.strip(),
        refresh_hours=refresh,
        errors=errors,
    )


def search_form(search) -> dict:
    """Valores del formulario de filtros de una búsqueda, sin símbolo ni miles."""
    return {
        "query_text": search.query_text,
        "min_price": (
            "" if search.min_price_cents is None
            else format_price_input(search.min_price_cents)
        ),
        "max_price": (
            "" if search.max_price_cents is None
            else format_price_input(search.max_price_cents)
        ),
        "category": search.category or "",
        "excluded_words": search.excluded_words,
        "refresh_hours": "" if search.refresh_hours is None else str(search.refresh_hours),
        "suppress_relists": search.suppress_relists,
    }


def search_state(search, store_paused: bool, *, configured: bool = True) -> str:
    """Estado de una búsqueda: sin configurar, error, pausa, apagada, pendiente u ok."""
    if not configured:
        return "unconfigured"
    if search.last_error:
        return "error"
    if store_paused:
        return "paused"
    if not search.active:
        return "off"
    if search.baseline_at is None:
        return "pending"
    return "ok"


def search_filters_text(search) -> str:
    """Resumen de los filtros activos de una búsqueda, o vacío."""
    parts: list[str] = []
    if search.min_price_cents is not None and search.max_price_cents is not None:
        parts.append(
            f"{price_text(search.min_price_cents)}–{price_text(search.max_price_cents)}"
        )
    elif search.min_price_cents is not None:
        parts.append(f"desde {price_text(search.min_price_cents)}")
    elif search.max_price_cents is not None:
        parts.append(f"hasta {price_text(search.max_price_cents)}")
    if search.excluded_words:
        parts.append(f"sin «{search.excluded_words}»")
    if search.category:
        parts.append(f"categoría {search.category}")
    return " · ".join(parts)


def sidebar_status(cycle: dict, stores: Sequence[dict]) -> dict:
    """Estado resumido del pie del menú: `ok` si todo responde, si no `warn`."""
    if cycle.get("state") == "stale":
        return {"kind": "warn", "text": "El vigilante no responde"}
    problems = [store for store in stores if store.get("state") in ("paused", "error")]
    if len(problems) == 1:
        store = problems[0]
        suffix = "en pausa" if store["state"] == "paused" else "con error"
        return {"kind": "warn", "text": f"{store['name']} {suffix}"}
    if len(problems) > 1:
        return {"kind": "warn", "text": f"{len(problems)} tiendas con problemas"}
    return {"kind": "ok", "text": "Todas las tiendas responden"}


def calm_title(title: str) -> str:
    """Baja el título si grita: 8 letras o más y más del 70 % en mayúsculas."""
    letters = [char for char in title if char.isalpha()]
    if len(letters) < 8:
        return title
    uppercase = sum(1 for char in letters if char.isupper())
    if uppercase / len(letters) <= 0.70:
        return title
    tokens = re.split(r"(\s+)", title)
    result: list[str] = []
    first_word = True
    for token in tokens:
        if not token or token.isspace():
            result.append(token)
            continue
        if any(char.isdigit() for char in token):
            result.append(token)
            continue
        word_letters = sum(1 for char in token if char.isalpha())
        lowered = token.lower()
        if first_word or word_letters > 3:
            for index, char in enumerate(lowered):
                if char.isalpha():
                    lowered = lowered[:index] + char.upper() + lowered[index + 1 :]
                    break
        result.append(lowered)
        if word_letters:
            first_word = False
    return "".join(result)


def photo_url(url: str | None) -> str | None:
    """URL de la foto, o None si falta o es la imagen genérica de «sin foto»."""
    if not url or "img_no_foto" in url:
        return None
    return url


def safe_url(value: str | None) -> str:
    """URL http(s) con host; cualquier otro valor se sustituye por «#»."""
    if not value:
        return "#"
    text = str(value)
    try:
        parsed = urlsplit(text)
    except ValueError:
        return "#"
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return "#"
    return text


def ad_notes(result, tz: ZoneInfo) -> list[str]:
    """Notas del anuncio en orden: subasta, resubido, reaparece y ya estaba."""
    notes: list[str] = []
    if result.is_auction:
        if result.auction_ends_at is None:
            notes.append("Subasta")
        else:
            ends = result.auction_ends_at.astimezone(tz)
            notes.append(f"Subasta, termina {ends:%d/%m %H:%M}")
    if result.relist_of is not None:
        notes.append("Resubido")
    if result.reappeared:
        notes.append("Reaparece")
    if result.in_baseline:
        notes.append("Ya estaba")
    return notes


def group_by_day(results, tz, now: datetime) -> list[dict]:
    """Resultados agrupados por día local con el título de `_day_title`."""
    return [
        {"title": group["title"], "ads": group["items"]}
        for group in _group_by_day(results, tz, now, lambda result: result.first_seen_at)
    ]


def _group_by_day(items, tz, now: datetime, when) -> list[dict]:
    today = now.astimezone(tz).date()
    grouped: dict[date, list] = {}
    for item in items:
        day = when(item).astimezone(tz).date()
        grouped.setdefault(day, []).append(item)
    return [
        {"title": _day_title(day, today, tz), "items": day_items}
        for day, day_items in grouped.items()
    ]


def cycle_state(
    heartbeat_at: datetime | None, now: datetime, loop_interval_seconds: int
) -> str:
    """Ciclo del monitor: `none` sin latido, `stale` pasado 3 × intervalo, si no `ok`."""
    if heartbeat_at is None:
        return "none"
    if schedule.is_stale(
        heartbeat_at,
        now,
        timedelta(seconds=loop_interval_seconds),
        grace_factor=STALE_FACTOR,
    ):
        return "stale"
    return "ok"


def cycle_info(
    heartbeat_at: datetime | None,
    now: datetime,
    loop_interval_seconds: int,
    tz: ZoneInfo,
) -> dict:
    """Estado del ciclo y sus textos para la cabecera."""
    state = cycle_state(heartbeat_at, now, loop_interval_seconds)
    if heartbeat_at is None:
        return {
            "state": state,
            "relative": "Sin ciclos todavía",
            "iso": "",
            "title": "",
            "summary": "sin ciclos todavía",
        }
    relative = timefmt.relative_past(heartbeat_at, now)
    return {
        "state": state,
        "relative": relative,
        "iso": heartbeat_at.isoformat(),
        "title": timefmt.date_time(heartbeat_at, tz),
        "summary": f"último ciclo {relative}",
    }


def store_status(
    store_id: str, name: str, store_state: StoreState, now: datetime, tz: ZoneInfo
) -> dict:
    """Estado de una tienda para la cabecera: `ok`, `paused` o `error`."""
    if store_state.blocked_until is not None and store_state.blocked_until > now:
        local = store_state.blocked_until.astimezone(tz)
        return {
            "id": store_id,
            "name": name,
            "state": "paused",
            "detail": f"en pausa hasta {local:%H:%M}",
            "summary": f"{name} en pausa hasta las {local:%H:%M}",
        }
    if store_state.last_error:
        return {
            "id": store_id,
            "name": name,
            "state": "error",
            "detail": "con error",
            "summary": f"{name} con error",
        }
    return {
        "id": store_id,
        "name": name,
        "state": "ok",
        "detail": "",
        "summary": f"{name} funciona",
    }


def pause_texts(
    store_name: str, store_state: StoreState, now: datetime, tz: ZoneInfo
) -> tuple[bool, str, str]:
    """`paused` y los textos de la tienda en pausa (o `False` y vacíos)."""
    if store_state.blocked_until is None or store_state.blocked_until <= now:
        return False, "", ""
    local = store_state.blocked_until.astimezone(tz)
    return (
        True,
        f"{store_name} está en pausa hasta las {local:%H:%M}.",
        f"En pausa hasta {local:%H:%M}",
    )


def check_texts(item: Item, now: datetime, tz: ZoneInfo) -> dict:
    """ISO y textos relativos de la última y la próxima comprobación."""
    return {
        "next_check_iso": item.next_check_at.isoformat(),
        "next_check_title": timefmt.date_time(item.next_check_at, tz),
        "next_check_relative": timefmt.relative_future(item.next_check_at, now),
        "checked_iso": (
            item.last_checked_at.isoformat() if item.last_checked_at else ""
        ),
        "checked_title": (
            timefmt.date_time(item.last_checked_at, tz) if item.last_checked_at else ""
        ),
        "checked_relative": (
            timefmt.relative_past(item.last_checked_at, now)
            if item.last_checked_at
            else "sin comprobar"
        ),
    }


def system_summary(
    heartbeat_at: datetime | None,
    now: datetime,
    loop_interval_seconds: int,
    tz: ZoneInfo,
    stores: Sequence[tuple[str, str, StoreState]],
) -> tuple[dict, list[dict], str]:
    """Ciclo, estados de tienda y texto del `aria-label` de la cabecera."""
    cycle = cycle_info(heartbeat_at, now, loop_interval_seconds, tz)
    statuses = [
        store_status(store_id, name, state, now, tz)
        for store_id, name, state in stores
    ]
    text = "; ".join([cycle["summary"], *(status["summary"] for status in statuses)])
    return cycle, statuses, text


def group_events(events: list[Event], tz, now: datetime) -> list[DayGroup]:
    """Agrupa los eventos por día local con «Hoy · …», «Ayer · …» o la fecha."""
    groups = _group_by_day(events, tz, now, lambda event: event.at)
    return [DayGroup(group["title"], group["items"]) for group in groups]


def _day_title(day: date, today: date, tz) -> str:
    label = f"{day.day} {timefmt.MONTHS[day.month - 1]}"
    if day == today:
        return f"Hoy · {label}"
    if day == today - timedelta(days=1):
        return f"Ayer · {label}"
    return f"{label} {day.year}"
