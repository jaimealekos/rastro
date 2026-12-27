"""Tienda de búsqueda ebay.es por la API Browse oficial (`item_summary/search`)."""

import json
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urlparse

from rastro.fetchrequest import FetchRequest
from rastro.searches import register
from rastro.searches.base import Listing, SearchPage, SearchQuery
from rastro.stores.base import Blocked, ParseError, parse_decimal_price

_SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
_LIMIT = 50


def _euros(cents: int) -> str:
    """Euros con dos decimales siempre («5.00», «199.50»)."""
    return f"{cents // 100}.{cents % 100:02d}"


def _price_filter(query: SearchQuery) -> str | None:
    """Filtro de precio de la API; `None` si la búsqueda no tiene límites."""
    if query.min_price_cents is None and query.max_price_cents is None:
        return None
    low = _euros(query.min_price_cents) if query.min_price_cents is not None else ""
    high = _euros(query.max_price_cents) if query.max_price_cents is not None else ""
    return f"price:[{low}..{high}],priceCurrency:EUR"


def _offset(url: str) -> int:
    """`offset` de la url de la petición; 0 si no viene."""
    values = parse_qs(urlparse(url).query).get("offset") or []
    if values and values[0].isdigit():
        return int(values[0])
    return 0


def _datetime(raw: object) -> datetime | None:
    """Fecha ISO 8601 de la API (con `Z`) a `datetime` con zona; `None` si falta."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _price_cents(summary: dict, is_auction: bool) -> int | None:
    """Céntimos de la puja actual en subasta o del precio; `None` si no hay."""
    price = summary.get("currentBidPrice") if is_auction else None
    if not isinstance(price, dict) or price.get("value") is None:
        price = summary.get("price")
    if not isinstance(price, dict) or price.get("value") is None:
        return None
    currency = price.get("currency")
    if currency is not None and currency != "EUR":
        return None
    try:
        return parse_decimal_price(str(price["value"]))
    except ValueError:
        return None


def _username(summary: dict) -> str | None:
    """Nombre del vendedor; `None` si no viene."""
    seller = summary.get("seller")
    if not isinstance(seller, dict):
        return None
    username = seller.get("username")
    return username if isinstance(username, str) else None


def _image_url(summary: dict) -> str | None:
    """Imagen del resumen; `None` si no la hay."""
    image = summary.get("image")
    if not isinstance(image, dict):
        return None
    url = image.get("imageUrl")
    return url if isinstance(url, str) else None


def _listing(summary: object) -> Listing | None:
    """Un `Listing` a partir de un `itemSummary`; `None` si le falta algún dato."""
    if not isinstance(summary, dict):
        return None
    listing_id = summary.get("legacyItemId")
    title = summary.get("title")
    url = summary.get("itemWebUrl")
    if (
        not isinstance(listing_id, (str, int))
        or isinstance(listing_id, bool)
        or not str(listing_id).strip()
        or not isinstance(title, str)
        or not title.strip()
        or not isinstance(url, str)
        or not url.strip()
    ):
        return None
    options = summary.get("buyingOptions")
    is_auction = isinstance(options, list) and "AUCTION" in options
    try:
        numeric_id = int(listing_id)
    except (TypeError, ValueError):
        numeric_id = None
    return Listing(
        listing_id=str(listing_id),
        title=title,
        url=url,
        price_cents=_price_cents(summary, is_auction),
        image_url=_image_url(summary),
        seller=_username(summary),
        is_auction=is_auction,
        auction_ends_at=_datetime(summary.get("itemEndDate")) if is_auction else None,
        listed_at=_datetime(summary.get("itemCreationDate")),
        numeric_id=numeric_id,
    )


class EbaySearch:
    """Implementación del protocolo `SearchSource` para ebay.es."""

    id = "ebay"
    name = "eBay.es"

    def request_for(self, query: SearchQuery, cursor: str | None) -> FetchRequest:
        params = [
            ("q", query.text),
            ("sort", "newlyListed"),
            ("limit", str(_LIMIT)),
            ("offset", cursor if cursor is not None else "0"),
        ]
        price_filter = _price_filter(query)
        if price_filter is not None:
            params.append(("filter", price_filter))
        if query.category is not None:
            params.append(("category_ids", query.category))
        return FetchRequest(f"{_SEARCH_URL}?{urlencode(params)}", auth="ebay")

    def web_url(self, query: SearchQuery) -> str:
        """Página pública de búsqueda de eBay.es con los mismos filtros."""
        params = [("_nkw", query.text), ("_sop", "10")]
        if query.min_price_cents is not None:
            params.append(("_udlo", _euros(query.min_price_cents)))
        if query.max_price_cents is not None:
            params.append(("_udhi", _euros(query.max_price_cents)))
        if query.category is not None:
            params.append(("_sacat", query.category))
        return f"https://www.ebay.es/sch/i.html?{urlencode(params)}"

    def parse(
        self, status: int, text: str, url: str, fetched_at: datetime
    ) -> SearchPage:
        if status in (429, 503):
            raise Blocked("eBay ha bloqueado la petición")
        if status in (401, 403):
            raise ParseError(f"eBay rechazó la petición (estado {status})")
        if status != 200:
            raise ParseError(f"eBay respondió HTTP {status}")

        try:
            data = json.loads(text)
            summaries = data.get("itemSummaries")
        except (ValueError, TypeError, AttributeError):
            raise ParseError("eBay: la respuesta de búsqueda no se reconoce")
        if data.get("total") == 0 or not summaries:
            return SearchPage(listings=(), next_cursor=None, no_results=True)
        if not isinstance(summaries, list):
            raise ParseError("eBay: la respuesta de búsqueda no se reconoce")

        listings = tuple(
            listing
            for summary in summaries
            if (listing := _listing(summary)) is not None
        )
        if not listings:
            raise ParseError("eBay: ningún resumen de la búsqueda se entiende")
        next_cursor = str(_offset(url) + _LIMIT) if data.get("next") else None
        return SearchPage(
            listings=listings,
            next_cursor=next_cursor,
            no_results=False,
        )


SOURCE = EbaySearch()
register(SOURCE)
