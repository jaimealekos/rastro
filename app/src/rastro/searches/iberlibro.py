"""Tienda de búsqueda iberlibro.com: url del buscador y listado de libros."""

import json
import re
from datetime import datetime
from decimal import Decimal
from html import unescape
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from selectolax.parser import HTMLParser

from rastro._vendor.webstalker.classify import detect_bot_wall
from rastro.fetchrequest import FetchRequest
from rastro.searches import register
from rastro.searches.base import Listing, SearchPage, SearchQuery
from rastro.stores.base import Blocked, ParseError, parse_decimal_price

_BASE = "https://www.iberlibro.com"
_PAGE_SIZE = 30
_WHITESPACE_RE = re.compile(r"\s+")


def _euros(cents: int) -> str:
    """Euros como texto: enteros si el importe es exacto, con decimales si no."""
    return format((Decimal(cents) / 100).normalize(), "f")


def _clean_text(value: object) -> str:
    """Texto con entidades resueltas y espacios colapsados; vacío si no es texto."""
    if not isinstance(value, str):
        return ""
    return _WHITESPACE_RE.sub(" ", unescape(value)).strip()


def _iter_ld_objects(data: object):
    """Recorre los objetos JSON-LD, incluidas listas y `@graph`."""
    if isinstance(data, list):
        for item in data:
            yield from _iter_ld_objects(item)
    elif isinstance(data, dict):
        yield data
        graph = data.get("@graph")
        if isinstance(graph, list):
            yield from _iter_ld_objects(graph)


def _item_list(tree: HTMLParser) -> list | None:
    """`itemListElement` del primer JSON-LD de tipo `ItemList`; `None` si no hay."""
    for node in tree.css('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.text())
        except (ValueError, TypeError):
            continue
        for obj in _iter_ld_objects(data):
            type_value = obj.get("@type")
            is_item_list = (
                isinstance(type_value, str) and type_value.lower() == "itemlist"
            ) or (
                isinstance(type_value, list)
                and any(
                    isinstance(part, str) and part.lower() == "itemlist"
                    for part in type_value
                )
            )
            elements = obj.get("itemListElement")
            if is_item_list and isinstance(elements, list):
                return elements
    return None


def _offer(item: dict) -> dict | None:
    """La oferta JSON-LD del libro; `None` si falta."""
    offers = item.get("offers")
    if isinstance(offers, dict):
        return offers
    if isinstance(offers, list):
        for offer in offers:
            if isinstance(offer, dict):
                return offer
    return None


def _price_cents(offer: dict) -> int | None:
    """Céntimos de la oferta si es en EUR y se entiende; si no, `None`."""
    currency = offer.get("priceCurrency")
    if not isinstance(currency, str) or currency.upper() != "EUR":
        return None
    raw = offer.get("price")
    if raw is None:
        return None
    try:
        return parse_decimal_price(str(raw))
    except ValueError:
        return None


def _image_url(raw: object) -> str | None:
    """Primera imagen como url absoluta; `None` si falta."""
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if isinstance(raw, dict):
        raw = raw.get("url")
    if isinstance(raw, str) and raw.strip():
        return urljoin(_BASE, raw.strip())
    return None


def _seller_name(offer: dict) -> str | None:
    """Nombre del vendedor de la oferta; `None` si no viene."""
    seller = offer.get("seller")
    if not isinstance(seller, dict):
        return None
    name = _clean_text(seller.get("name"))
    return name or None


def _listing(item: object) -> Listing | None:
    """Un `Listing` a partir de un `item` JSON-LD; `None` si está incompleto."""
    if not isinstance(item, dict):
        return None
    offer = _offer(item)
    if offer is None:
        return None
    sku = offer.get("sku")
    listing_id = str(sku).strip() if sku is not None else ""
    title = _clean_text(item.get("name"))
    url = item.get("url")
    url = url.strip() if isinstance(url, str) else ""
    if not listing_id or not title or not url:
        return None
    try:
        numeric_id = int(listing_id)
    except ValueError:
        numeric_id = None
    return Listing(
        listing_id=listing_id,
        title=title,
        url=urljoin(_BASE, url),
        price_cents=_price_cents(offer),
        image_url=_image_url(item.get("image")),
        seller=_seller_name(offer),
        is_auction=False,
        auction_ends_at=None,
        listed_at=None,
        numeric_id=numeric_id,
    )


def _current_offset(url: str) -> int:
    """`bsi` de la url actual; 0 si no viene."""
    values = parse_qs(urlparse(url).query).get("bsi") or []
    if values and values[0].isdigit():
        return int(values[0])
    return 0


def _next_cursor(tree: HTMLParser, url: str) -> str | None:
    """`bsi` siguiente si algún enlace del paginador apunta a él; si no, `None`."""
    target = str(_current_offset(url) + _PAGE_SIZE)
    for node in tree.css("a[href]"):
        href = node.attributes.get("href") or ""
        values = parse_qs(urlparse(href).query).get("bsi") or []
        if values and values[0] == target:
            return target
    return None


class IberlibroSearch:
    """Implementación del protocolo `SearchSource` para iberlibro.com."""

    id = "iberlibro"
    name = "IberLibro"

    def request_for(self, query: SearchQuery, cursor: str | None) -> FetchRequest:
        params = [("kn", query.text), ("sortby", "0")]
        if query.min_price_cents is not None:
            params.append(("prl", _euros(query.min_price_cents)))
        if query.max_price_cents is not None:
            params.append(("prh", _euros(query.max_price_cents)))
        if cursor is not None:
            params.append(("bsi", cursor))
        return FetchRequest(f"{_BASE}/servlet/SearchResults?{urlencode(params)}")

    def web_url(self, query: SearchQuery) -> str:
        """Página pública del buscador, la misma que la de la petición."""
        return self.request_for(query, None).url

    def parse(
        self, status: int, text: str, url: str, fetched_at: datetime
    ) -> SearchPage:
        if status in (403, 429, 503) or detect_bot_wall(text) is not None:
            raise Blocked("iberlibro ha pedido verificación")
        if status != 200:
            raise ParseError(f"iberlibro respondió HTTP {status}: {url}")

        tree = HTMLParser(text)
        elements = _item_list(tree)
        if elements is None:
            if "No pudimos encontrar coincidencias exactas" in text:
                return SearchPage(listings=(), next_cursor=None, no_results=True)
            raise ParseError(f"iberlibro: no se reconoce la página de resultados: {url}")
        if not elements:
            return SearchPage(listings=(), next_cursor=None, no_results=True)

        listings = []
        for element in elements:
            item = element.get("item") if isinstance(element, dict) else None
            listing = _listing(item)
            if listing is not None:
                listings.append(listing)
        if not listings:
            raise ParseError(f"iberlibro: ningún anuncio de la página se entiende: {url}")
        return SearchPage(
            listings=tuple(listings),
            next_cursor=_next_cursor(tree, url),
            no_results=False,
        )


SOURCE = IberlibroSearch()
register(SOURCE)
