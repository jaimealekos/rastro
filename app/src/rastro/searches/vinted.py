"""Búsqueda en Vinted: url, datos `__next_f` de Next.js y listado."""

import html as html_lib
import json
from datetime import datetime
from decimal import Decimal
from urllib.parse import urlencode, urljoin

from rastro._vendor.webstalker.classify import detect_bot_wall
from rastro.fetchrequest import FetchRequest
from rastro.searches import register
from rastro.searches.base import Listing, SearchPage, SearchQuery
from rastro.stores.base import Blocked, ParseError, parse_decimal_price

_BASE = "https://www.vinted.es/"
_SEARCH_URL = "https://www.vinted.es/catalog"
_NEXT_F = "self.__next_f.push([1,"
_ITEMS_MARKER = '"items":{"items":['


def _euros(cents: int) -> str:
    """Euros como texto: enteros si el importe es exacto, con decimales si no."""
    return format((Decimal(cents) / 100).normalize(), "f")


def _clean_title(raw: object) -> str:
    """Título de un JSON con entidades resueltas y espacios colapsados."""
    if not isinstance(raw, str):
        return ""
    return " ".join(html_lib.unescape(raw).split())


def _next_f_text(text: str) -> str:
    """Decodifica las cadenas de `self.__next_f.push([1,"..."])` y las une."""
    decoder = json.JSONDecoder()
    chunks: list[str] = []
    pos = 0
    while True:
        index = text.find(_NEXT_F, pos)
        if index < 0:
            break
        start = index + len(_NEXT_F)
        while start < len(text) and text[start].isspace():
            start += 1
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            pos = start + 1
            continue
        if isinstance(value, str):
            chunks.append(value)
        pos = end
    return "".join(chunks)


def _page_data(text: str) -> tuple[list, dict]:
    """Lista de items y paginación del vuelo de datos de la página."""
    joined = _next_f_text(text)
    index = joined.find(_ITEMS_MARKER)
    if index < 0:
        raise ValueError("faltan los items de la búsqueda")
    start = index + len(_ITEMS_MARKER) - 1
    decoder = json.JSONDecoder()
    items, end = decoder.raw_decode(joined, start)
    if not isinstance(items, list):
        raise ValueError("los items no son una lista")

    marker = '"pagination":'
    page_index = joined.find(marker, end)
    if page_index < 0:
        raise ValueError("falta la paginación")
    page_start = page_index + len(marker)
    while page_start < len(joined) and joined[page_start].isspace():
        page_start += 1
    pagination, _ = decoder.raw_decode(joined, page_start)
    if not isinstance(pagination, dict):
        raise ValueError("la paginación no es un objeto")
    return items, pagination


def _required_int(data: dict, key: str) -> int:
    value = data.get(key)
    if value is None or isinstance(value, bool):
        raise ValueError(f"falta {key}")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{key} no es un entero") from None


def _price_cents(price: object) -> int | None:
    """Céntimos de `price.amount` si la moneda es EUR; si no, `None`."""
    if not isinstance(price, dict):
        return None
    if price.get("currencyCode") != "EUR":
        return None
    amount = price.get("amount")
    if amount is None or isinstance(amount, bool):
        return None
    try:
        return parse_decimal_price(str(amount))
    except (ValueError, TypeError):
        return None


def _absolute(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not raw:
        return None
    return urljoin(_BASE, raw)


def _listing(item: object) -> Listing | None:
    """Un `Listing` de un item; `None` si le falta id, título o url."""
    if not isinstance(item, dict):
        return None
    id_raw = item.get("id")
    if id_raw is None or isinstance(id_raw, bool):
        return None
    id_text = str(id_raw).strip()
    if not id_text:
        return None
    try:
        numeric_id = int(id_text)
    except ValueError:
        return None

    product = item.get("productItem")
    if not isinstance(product, dict):
        return None
    title = _clean_title(product.get("title"))
    url = _absolute(product.get("url"))
    if not title or url is None:
        return None

    user = product.get("user")
    seller = None
    if isinstance(user, dict):
        user_id = user.get("id")
        if user_id is not None and not isinstance(user_id, bool):
            seller = str(user_id).strip() or None

    return Listing(
        listing_id=id_text,
        title=title,
        url=url,
        price_cents=_price_cents(product.get("price")),
        image_url=_absolute(product.get("thumbnailUrl")),
        seller=seller,
        is_auction=False,
        auction_ends_at=None,
        listed_at=None,
        numeric_id=numeric_id,
    )


class VintedSearch:
    """Implementación del protocolo `SearchSource` para Vinted."""

    id = "vinted"
    name = "Vinted"

    def request_for(self, query: SearchQuery, cursor: str | None) -> FetchRequest:
        params = [("search_text", query.text), ("order", "newest_first")]
        has_limit = (
            query.min_price_cents is not None or query.max_price_cents is not None
        )
        if query.min_price_cents is not None:
            params.append(("price_from", _euros(query.min_price_cents)))
        if query.max_price_cents is not None:
            params.append(("price_to", _euros(query.max_price_cents)))
        if has_limit:
            params.append(("currency", "EUR"))
        if cursor is not None:
            params.append(("page", cursor))
        return FetchRequest(f"{_SEARCH_URL}?{urlencode(params)}")

    def web_url(self, query: SearchQuery) -> str:
        return self.request_for(query, None).url

    def parse(
        self, status: int, text: str, url: str, fetched_at: datetime
    ) -> SearchPage:
        if status in (403, 429, 503) or detect_bot_wall(text) is not None:
            raise Blocked(f"Vinted ha pedido verificación: {url}")
        if status != 200:
            raise ParseError(f"Vinted respondió HTTP {status}: {url}")

        try:
            items, pagination = _page_data(text)
            current_page = _required_int(pagination, "current_page")
            total_pages = _required_int(pagination, "total_pages")
            total_entries = _required_int(pagination, "total_entries")
        except (ValueError, TypeError):
            raise ParseError(
                f"Vinted: no reconozco la respuesta de búsqueda: {url}"
            ) from None

        no_results = total_entries == 0
        next_cursor = None
        if total_entries > 0 and current_page < total_pages:
            next_cursor = str(current_page + 1)

        listings: list[Listing] = []
        malformed = 0
        for item in items:
            listing = _listing(item)
            if listing is None:
                malformed += 1
                continue
            listings.append(listing)
        if items and not listings and malformed:
            raise ParseError(
                f"Vinted: no entiendo ningún anuncio de la búsqueda: {url}"
            )

        return SearchPage(
            listings=tuple(listings),
            next_cursor=next_cursor,
            no_results=no_results,
        )


SOURCE = VintedSearch()
register(SOURCE)
