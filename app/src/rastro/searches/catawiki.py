"""Tienda de búsqueda catawiki.com: url del buscador y listado de lotes."""

import json
import re
from datetime import datetime
from html import unescape
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from selectolax.parser import HTMLParser

from rastro._vendor.webstalker.classify import detect_bot_wall
from rastro.fetchrequest import FetchRequest
from rastro.searches import register
from rastro.searches.base import Listing, SearchPage, SearchQuery
from rastro.stores.base import Blocked, ParseError, parse_decimal_price

_BASE = "https://www.catawiki.com"
_PER_PAGE = 48
_WHITESPACE_RE = re.compile(r"\s+")


def _clean_text(value: object) -> str:
    """Texto con entidades resueltas y espacios colapsados; vacío si no es texto."""
    if not isinstance(value, str):
        return ""
    return _WHITESPACE_RE.sub(" ", unescape(value)).strip()


def _page_props(html: str) -> dict | None:
    """`props.pageProps` del `__NEXT_DATA__`; `None` si no está o no se entiende."""
    tree = HTMLParser(html)
    node = tree.css_first("script#__NEXT_DATA__")
    if node is None:
        return None
    try:
        data = json.loads(node.text())
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    props = data.get("props")
    page_props = props.get("pageProps") if isinstance(props, dict) else None
    return page_props if isinstance(page_props, dict) else None


def _title(lot: dict) -> str:
    """Título del lote y, si hay, su subtítulo separado por «. »."""
    title = _clean_text(lot.get("title"))
    if not title:
        return ""
    subtitle = _clean_text(lot.get("subtitle"))
    return f"{title}. {subtitle}" if subtitle else title


def _price_cents(lot: dict) -> int | None:
    """Céntimos de `buyNow.price_eur`; `None` si no hay compra directa o es ilegible."""
    buy_now = lot.get("buyNow")
    if not isinstance(buy_now, dict):
        return None
    raw = buy_now.get("price_eur")
    if raw is None:
        return None
    try:
        return parse_decimal_price(str(raw))
    except ValueError:
        return None


def _listing(lot: object) -> Listing | None:
    """Un `Listing` a partir de un lote; `None` si le falta id, título o url."""
    if not isinstance(lot, dict):
        return None
    raw_id = lot.get("id")
    listing_id = str(raw_id).strip() if raw_id is not None else ""
    title = _title(lot)
    raw_url = lot.get("url")
    url = raw_url.strip() if isinstance(raw_url, str) else ""
    if not listing_id or not title or not url:
        return None
    try:
        numeric_id = int(listing_id)
    except ValueError:
        numeric_id = None
    image = lot.get("thumbImageUrl")
    image_url = (
        urljoin(_BASE, image.strip())
        if isinstance(image, str) and image.strip()
        else None
    )
    return Listing(
        listing_id=listing_id,
        title=title,
        url=urljoin(_BASE, url),
        price_cents=_price_cents(lot),
        image_url=image_url,
        seller=None,
        is_auction=not isinstance(lot.get("buyNow"), dict),
        auction_ends_at=None,
        listed_at=None,
        numeric_id=numeric_id,
    )


def _current_page(url: str, page_props: dict) -> int:
    """Página actual según la respuesta o, si no viene, según la url."""
    current = page_props.get("currentPage")
    if isinstance(current, int) and not isinstance(current, bool) and current > 0:
        return current
    values = parse_qs(urlparse(url).query).get("page") or []
    if values and values[0].isdigit():
        return int(values[0])
    return 1


def _next_cursor(search: dict, page: int) -> str | None:
    """Página siguiente como texto si queda alguna según `total`."""
    total = search.get("total")
    if isinstance(total, (int, float)) and not isinstance(total, bool):
        if total > page * _PER_PAGE:
            return str(page + 1)
    return None


class CatawikiSearch:
    """Implementación del protocolo `SearchSource` para catawiki.com."""

    id = "catawiki"
    name = "Catawiki"
    newest_first = False

    def request_for(self, query: SearchQuery, cursor: str | None) -> FetchRequest:
        params = [("q", query.text)]
        if cursor is not None:
            params.append(("page", cursor))
        return FetchRequest(f"{_BASE}/es/s?{urlencode(params)}")

    def web_url(self, query: SearchQuery) -> str:
        """Página pública de búsqueda, la misma que la de la petición."""
        return self.request_for(query, None).url

    def parse(
        self, status: int, text: str, url: str, fetched_at: datetime
    ) -> SearchPage:
        if status in (403, 429, 503) or detect_bot_wall(text) is not None:
            raise Blocked("catawiki ha pedido verificación")
        if status != 200:
            raise ParseError(f"catawiki respondió HTTP {status}: {url}")

        page_props = _page_props(text)
        if page_props is None:
            raise ParseError(f"catawiki: no se reconoce la página de resultados: {url}")
        search = page_props.get("searchLots")
        if not isinstance(search, dict) or not isinstance(search.get("lots"), list):
            raise ParseError(f"catawiki: la respuesta de búsqueda no se reconoce: {url}")
        raw_lots = search["lots"]
        if not raw_lots:
            return SearchPage(listings=(), next_cursor=None, no_results=True)

        listings = []
        matching_lots = 0
        for lot in raw_lots:
            if isinstance(lot, dict) and lot.get("isVectorSearchResult"):
                continue
            matching_lots += 1
            listing = _listing(lot) if isinstance(lot, dict) else None
            if listing is not None:
                listings.append(listing)
        if matching_lots and not listings:
            raise ParseError(f"catawiki: ningún lote de la página se entiende: {url}")
        if not listings:
            return SearchPage(listings=(), next_cursor=None, no_results=False)

        page = _current_page(url, page_props)
        return SearchPage(
            listings=tuple(listings),
            next_cursor=_next_cursor(search, page),
            no_results=False,
        )


SOURCE = CatawikiSearch()
register(SOURCE)
