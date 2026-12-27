"""Tienda de búsqueda delcampe.net: url del buscador y listado de anuncios."""

import re
from datetime import datetime
from decimal import Decimal
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from selectolax.parser import HTMLParser

from rastro._vendor.webstalker.classify import detect_bot_wall
from rastro.fetchrequest import FetchRequest
from rastro.searches import register
from rastro.searches.base import Listing, SearchPage, SearchQuery
from rastro.stores.base import Blocked, ParseError, parse_eur

_BASE = "https://www.delcampe.net"
_SEARCH_PATH = "/es/coleccionismo/search"
_WHITESPACE_RE = re.compile(r"\s+")


def _euros(cents: int) -> str:
    """Euros como texto: enteros si el importe es exacto, con decimales si no."""
    return format((Decimal(cents) / 100).normalize(), "f")


def _clean_text(value: object) -> str:
    """Texto con espacios colapsados; vacío si no es texto."""
    if not isinstance(value, str):
        return ""
    return _WHITESPACE_RE.sub(" ", value).strip()


def _term(query_text: str) -> tuple[str, bool]:
    """Texto del término y si hay que buscar la frase entera."""
    text = query_text.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1], True
    return text, False


def _price_from_card(card) -> int | None:
    """Céntimos de `.item-price`; `None` si falta o no se entiende."""
    node = card.css_first(".item-price")
    if node is None:
        return None
    try:
        return parse_eur(node.text())
    except ValueError:
        return None


def _image_from_card(card) -> str | None:
    """Url absoluta de la imagen del anuncio; `None` si falta."""
    img = card.css_first("img")
    if img is None:
        return None
    raw = img.attributes.get("data-lazy")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return urljoin(_BASE, raw.strip())


def _listing(card) -> Listing | None:
    """Un `Listing` a partir de una tarjeta; `None` si le falta id, título o url."""
    raw_id = card.attributes.get("id") or ""
    listing_id = raw_id[len("item-") :].strip() if raw_id.startswith("item-") else ""
    link = card.css_first("a.item-link")
    if not listing_id or link is None:
        return None
    href = link.attributes.get("href") or ""
    href = href.strip()
    raw_title = link.attributes.get("title") or link.text()
    title = _clean_text(raw_title)
    if not href or not title:
        return None
    selling = card.css_first(".selling-type[title]")
    selling_type = selling.attributes.get("title") if selling is not None else ""
    try:
        numeric_id = int(listing_id)
    except ValueError:
        numeric_id = None
    return Listing(
        listing_id=listing_id,
        title=title,
        url=urljoin(_BASE, href),
        price_cents=_price_from_card(card),
        image_url=_image_from_card(card),
        seller=None,
        is_auction=(selling_type or "").strip().lower() == "puja",
        auction_ends_at=None,
        listed_at=None,
        numeric_id=numeric_id,
    )


def _current_page(url: str) -> int:
    """Número de página según `page` de la url; 1 si no viene."""
    values = parse_qs(urlparse(url).query).get("page") or []
    if values and values[0].isdigit():
        return int(values[0])
    return 1


def _next_cursor(tree: HTMLParser, url: str) -> str | None:
    """Página siguiente si hay un enlace de paginación español a ella."""
    target = str(_current_page(url) + 1)
    for node in tree.css("a[href]"):
        href = node.attributes.get("href") or ""
        parsed = urlparse(href)
        if parsed.path != _SEARCH_PATH:
            continue
        values = parse_qs(parsed.query).get("page") or []
        if values and values[0] == target:
            return target
    return None


class DelcampeSearch:
    """Implementación del protocolo `SearchSource` para delcampe.net."""

    id = "delcampe"
    name = "Delcampe"

    def request_for(self, query: SearchQuery, cursor: str | None) -> FetchRequest:
        term, phrase = _term(query.text)
        params = [
            ("term", term),
            ("order", "sale_start_datetime"),
            ("size", "60"),
        ]
        if phrase:
            params.append(("search_mode", "phrase"))
        if cursor is not None:
            params.append(("page", cursor))
        if query.min_price_cents is not None:
            params.append(("min_price", _euros(query.min_price_cents)))
        if query.max_price_cents is not None:
            params.append(("max_price", _euros(query.max_price_cents)))
        if (
            query.min_price_cents is not None
            or query.max_price_cents is not None
        ):
            params.append(("currency", "EUR"))
        return FetchRequest(f"{_BASE}{_SEARCH_PATH}?{urlencode(params)}")

    def web_url(self, query: SearchQuery) -> str:
        """Página pública del buscador, la misma que la de la petición."""
        return self.request_for(query, None).url

    def parse(
        self, status: int, text: str, url: str, fetched_at: datetime
    ) -> SearchPage:
        if status in (403, 429, 503) or detect_bot_wall(text) is not None:
            raise Blocked("delcampe ha pedido verificación")
        if status != 200:
            raise ParseError(f"delcampe respondió HTTP {status}: {url}")
        if "Ningún resultado para la búsqueda" in text:
            return SearchPage(listings=(), next_cursor=None, no_results=True)

        tree = HTMLParser(text)
        cards = tree.css('.item-listing > [id^="item-"]')
        if not cards:
            raise ParseError(f"delcampe: no se reconoce la página de resultados: {url}")
        listings = []
        for card in cards:
            listing = _listing(card)
            if listing is not None:
                listings.append(listing)
        if not listings:
            raise ParseError(f"delcampe: ningún anuncio de la página se entiende: {url}")
        return SearchPage(
            listings=tuple(listings),
            next_cursor=_next_cursor(tree, url),
            no_results=False,
        )


SOURCE = DelcampeSearch()
register(SOURCE)
