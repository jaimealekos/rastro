"""Tienda de búsqueda todocoleccion.net: url del buscador y listado de lotes."""

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

from selectolax.parser import HTMLParser

from rastro._vendor.webstalker.classify import detect_bot_wall
from rastro.fetchrequest import FetchRequest
from rastro.searches import register
from rastro.searches.base import Listing, SearchPage, SearchQuery
from rastro.stores.base import Blocked, ParseError, parse_eur

_BASE = "https://www.todocoleccion.net"
_WHITESPACE_RE = re.compile(r"\s+")
_MONEY_RE = re.compile(r"[^\d.,]")
_AUCTION_END_RE = re.compile(r"auction_datetime_end\"\s*:\s*\"([^\"]+)\"")
_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}


_CDN_HOST = "cloud10.todocoleccion.online"
_LARGE_IMAGE_SIZE = "600x600"


def large_image_url(url: str) -> str:
    """Url de la foto grande del CDN; de otro host devuelve la url intacta.

    El CDN sirve la misma ruta con extensión `.jpg` y `size=600x600` (JPEG sin
    recorte), aunque la url guardada sea `.webp` o traiga otro `size`.
    """
    parsed = urlparse(url)
    if parsed.hostname != _CDN_HOST or "/" not in parsed.path:
        return url
    directory, name = parsed.path.rsplit("/", 1)
    path = f"{directory}/{name.rsplit('.', 1)[0]}.jpg"
    return urlunparse(
        parsed._replace(path=path, query=f"size={_LARGE_IMAGE_SIZE}")
    )


def _euros_floor(cents: int) -> int:
    """Euros enteros del mínimo, redondeado hacia abajo."""
    return cents // 100


def _euros_ceil(cents: int) -> int:
    """Euros enteros del máximo, redondeado hacia arriba."""
    return -(-cents // 100)


def _parse_auction_end(text: str) -> datetime | None:
    """Fecha inglesa «October, 17 2026 19:28:00 +0200» sin depender del locale."""
    match = re.match(
        r"([A-Za-z]+),\s*(\d{1,2})\s+(\d{4})\s+"
        r"(\d{1,2}):(\d{2}):(\d{2})\s+([+-])(\d{2})(\d{2})",
        text.strip(),
    )
    if match is None:
        return None
    month = _MONTHS.get(match.group(1).lower())
    if month is None:
        return None
    offset = timedelta(hours=int(match.group(8)), minutes=int(match.group(9)))
    if match.group(7) == "-":
        offset = -offset
    return datetime(
        int(match.group(3)),
        month,
        int(match.group(2)),
        int(match.group(4)),
        int(match.group(5)),
        int(match.group(6)),
        tzinfo=timezone(offset),
    )


def _snapshot_value(card) -> str | None:
    """Valor de `wire:snapshot` de la tarjeta que lleva el fin de subasta."""
    for node in card.css("span"):
        value = node.attributes.get("wire:snapshot")
        if value and "auction_datetime_end" in value:
            return value
    return None


def _auction_from_card(card) -> tuple[bool, datetime | None]:
    """Subasta y su fin según el reloj de la tarjeta."""
    if card.css_first("i.bi-clock-history") is None:
        return False, None
    snapshot = _snapshot_value(card)
    if snapshot is None:
        return True, None
    match = _AUCTION_END_RE.search(snapshot)
    if match is None:
        return True, None
    return True, _parse_auction_end(match.group(1))


def _image_from_card(card, link) -> str | None:
    """Imagen del `data-image-url` del enlace o, si no, del `img`."""
    image = link.attributes.get("data-image-url")
    if image and image.strip():
        return image.strip()
    img = card.css_first("img")
    if img is None:
        return None
    image = img.attributes.get("data-image-url") or img.attributes.get("src")
    return image.strip() if image and image.strip() else None


def _price_from_card(card) -> int | None:
    """Precio de `.card-price`, ignorando el símbolo de moneda."""
    node = card.css_first(".card-price")
    if node is None:
        return None
    text = _MONEY_RE.sub("", node.text())
    try:
        return parse_eur(text)
    except ValueError:
        return None


def _listing_from_card(card) -> Listing | None:
    """Un `Listing` a partir de una tarjeta `div.card-lote`; `None` si no es válida."""
    listing_id = card.attributes.get("data-testid") or ""
    try:
        numeric_id = int(listing_id)
    except ValueError:
        return None
    link = card.css_first('a[id^="lot-title-"]')
    if link is None:
        raise ParseError(
            "todocoleccion: una tarjeta de resultados no tiene título o id"
        )
    is_auction, auction_ends_at = _auction_from_card(card)
    return Listing(
        listing_id=listing_id,
        title=_WHITESPACE_RE.sub(" ", link.text()).strip(),
        url=urljoin(_BASE, link.attributes.get("href") or ""),
        price_cents=_price_from_card(card),
        image_url=_image_from_card(card, link),
        seller=None,
        is_auction=is_auction,
        auction_ends_at=auction_ends_at,
        listed_at=None,
        numeric_id=numeric_id,
    )


def _is_no_results(tree: HTMLParser, text: str) -> bool:
    """True si la página dice que no hay resultados (las sugerencias no cuentan)."""
    if "opciones similares" in text.lower():
        return True
    counter = tree.css_first('[data-testid="lotesencontrados"]')
    return counter is not None and "sugerencias" in counter.text().lower()


def _current_page(url: str) -> int:
    """Número de la página actual según el `P` de la url (1 si no está)."""
    values = parse_qs(urlparse(url).query).get("P") or []
    if values and values[0].isdigit():
        return int(values[0])
    return 1


def _next_cursor(tree: HTMLParser, url: str) -> str | None:
    """`P` de la página siguiente si el paginador enlaza a ella; si no, `None`."""
    target = str(_current_page(url) + 1)
    for node in tree.css("a[href]"):
        pages = parse_qs(urlparse(node.attributes.get("href") or "").query).get("P")
        if pages and pages[0] == target:
            return target
    return None


class TodocoleccionSearch:
    """Implementación del protocolo `SearchSource` para todocoleccion.net."""

    id = "todocoleccion"
    name = "todocoleccion"

    def request_for(self, query: SearchQuery, cursor: str | None) -> FetchRequest:
        params = [("bu", query.text), ("O", "r")]
        if query.min_price_cents is not None:
            params.append(("preciodesde", str(_euros_floor(query.min_price_cents))))
        if query.max_price_cents is not None:
            params.append(("preciohasta", str(_euros_ceil(query.max_price_cents))))
        if query.category is not None:
            params.append(("sec", query.category))
        if cursor is not None:
            params.append(("P", cursor))
        return FetchRequest(f"{_BASE}/buscador?{urlencode(params)}")

    def web_url(self, query: SearchQuery) -> str:
        """Página pública del buscador, la misma que la de la petición."""
        return self.request_for(query, None).url

    def parse(
        self, status: int, text: str, url: str, fetched_at: datetime
    ) -> SearchPage:
        if status in (403, 429, 503) or detect_bot_wall(text) is not None:
            raise Blocked("todocoleccion ha pedido verificación")
        if status != 200:
            raise ParseError(f"todocoleccion respondió HTTP {status}")

        tree = HTMLParser(text)
        if _is_no_results(tree, text):
            return SearchPage(listings=(), next_cursor=None, no_results=True)

        cards = tree.css("div.card-lote")
        if not cards:
            raise ParseError("todocoleccion: no se reconoce la página de resultados")
        listings = tuple(
            listing
            for card in cards
            if (listing := _listing_from_card(card)) is not None
        )
        if not listings:
            raise ParseError("todocoleccion: ninguna tarjeta de resultados se entiende")
        return SearchPage(
            listings=listings,
            next_cursor=_next_cursor(tree, url),
            no_results=False,
        )


SOURCE = TodocoleccionSearch()
register(SOURCE)
