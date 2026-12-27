"""Tienda de búsqueda es.wallapop.com: url de su API JSON y listado de artículos."""

import json
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import urlencode

from rastro._vendor.webstalker.classify import detect_bot_wall
from rastro.fetchrequest import FetchRequest
from rastro.searches import register
from rastro.searches.base import Listing, SearchPage, SearchQuery
from rastro.stores.base import Blocked, ParseError, parse_decimal_price

_API = "https://api.wallapop.com/api/v3/search"
_ITEM_BASE = "https://es.wallapop.com/item/"
_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "X-DeviceOS": "0",
    "Origin": "https://es.wallapop.com",
    "Referer": "https://es.wallapop.com/",
}
DEFAULT_LATITUDE = 40.4168   # Madrid
DEFAULT_LONGITUDE = -3.7038


def _euros(cents: int) -> str:
    """Euros como texto: enteros si el importe es exacto, con decimales si no."""
    return format((Decimal(cents) / 100).normalize(), "f")


def _price_cents(price: object) -> int | None:
    """Céntimos de `price.amount`; `None` si falta, no es EUR o no es válido."""
    if not isinstance(price, dict):
        return None
    currency = price.get("currency")
    if currency is not None and currency != "EUR":
        return None
    amount = price.get("amount")
    if amount is None:
        return None
    try:
        return parse_decimal_price(str(amount))
    except ValueError:
        return None


def _medium_image(images: object) -> str | None:
    """Url mediana de la primera imagen; `None` si no la hay."""
    if not isinstance(images, list) or not images:
        return None
    first = images[0]
    urls = first.get("urls") if isinstance(first, dict) else None
    if not isinstance(urls, dict):
        return None
    medium = urls.get("medium")
    return medium if isinstance(medium, str) else None


def _created_at(raw: object) -> datetime | None:
    """Milisegundos epoch de `created_at` a UTC; `None` si falta."""
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return None
    try:
        return datetime.fromtimestamp(raw / 1000, tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _listing(item: object) -> Listing | None:
    """Un `Listing` a partir de un item del JSON; `None` si le falta algún dato."""
    if not isinstance(item, dict):
        return None
    listing_id = item.get("id")
    title = item.get("title")
    slug = item.get("web_slug")
    if (
        not isinstance(listing_id, (str, int))
        or isinstance(listing_id, bool)
        or not str(listing_id).strip()
        or not isinstance(title, str)
        or not title.strip()
        or not isinstance(slug, str)
        or not slug.strip()
    ):
        return None
    seller = item.get("user_id")
    return Listing(
        listing_id=str(listing_id),
        title=title,
        url=_ITEM_BASE + slug,
        price_cents=_price_cents(item.get("price")),
        image_url=_medium_image(item.get("images")),
        seller=seller if isinstance(seller, str) else None,
        is_auction=False,
        auction_ends_at=None,
        listed_at=_created_at(item.get("created_at")),
        numeric_id=None,
    )


class WallapopSearch:
    """Implementación del protocolo `SearchSource` para es.wallapop.com."""

    id = "wallapop"
    name = "Wallapop"

    def __init__(
        self, latitude: float = DEFAULT_LATITUDE, longitude: float = DEFAULT_LONGITUDE
    ) -> None:
        self._latitude = latitude
        self._longitude = longitude

    def request_for(self, query: SearchQuery, cursor: str | None) -> FetchRequest:
        params = [
            ("keywords", query.text),
            ("order_by", "newest"),
            ("source", "search_box"),
            ("latitude", str(self._latitude)),
            ("longitude", str(self._longitude)),
        ]
        if query.min_price_cents is not None:
            params.append(("min_sale_price", _euros(query.min_price_cents)))
        if query.max_price_cents is not None:
            params.append(("max_sale_price", _euros(query.max_price_cents)))
        if query.category is not None:
            params.append(("category_id", query.category))
        if cursor is not None:
            params.append(("next_page", cursor))
        return FetchRequest(f"{_API}?{urlencode(params)}", headers=_HEADERS)

    def web_url(self, query: SearchQuery) -> str:
        """Página pública de búsqueda de la web, con los mismos filtros."""
        params = [("keywords", query.text), ("order_by", "newest_first")]
        if query.min_price_cents is not None:
            params.append(("min_sale_price", _euros(query.min_price_cents)))
        if query.max_price_cents is not None:
            params.append(("max_sale_price", _euros(query.max_price_cents)))
        if query.category is not None:
            params.append(("category_id", query.category))
        return f"https://es.wallapop.com/app/search?{urlencode(params)}"

    def parse(
        self, status: int, text: str, url: str, fetched_at: datetime
    ) -> SearchPage:
        if status in (403, 429, 503) or detect_bot_wall(text) is not None:
            raise Blocked("wallapop ha pedido verificación")
        if status != 200:
            raise ParseError(f"wallapop respondió HTTP {status}")

        try:
            data = json.loads(text)
            items = data["data"]["section"]["payload"]["items"]
        except (ValueError, TypeError, KeyError):
            raise ParseError("wallapop: la respuesta de búsqueda no se reconoce")
        if not isinstance(items, list):
            raise ParseError("wallapop: la respuesta de búsqueda no se reconoce")

        meta = data.get("meta") or {}
        if not items:
            # Con `order_by=newest` cada página abarca 24 h: vacía pero con `next_page`
            # solo dice que no hay anuncios nuevos en ese día, no que la búsqueda falle.
            next_page = meta.get("next_page")
            return SearchPage(
                listings=(), next_cursor=next_page, no_results=not next_page
            )

        listings = tuple(
            listing
            for item in items
            if (listing := _listing(item)) is not None
        )
        if not listings:
            raise ParseError("wallapop: ningún anuncio de la respuesta se entiende")
        return SearchPage(
            listings=listings,
            next_cursor=meta.get("next_page"),
            no_results=False,
        )


SOURCE = WallapopSearch()
register(SOURCE)
