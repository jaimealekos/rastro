"""Búsqueda en MA-Shops: url, listado HTML y registro de la tienda."""

import re
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from selectolax.parser import HTMLParser

from rastro._vendor.webstalker.classify import detect_bot_wall
from rastro.fetchrequest import FetchRequest
from rastro.searches import register
from rastro.searches.base import Listing, SearchPage, SearchQuery
from rastro.stores.base import Blocked, ParseError, parse_eur

_BASE = "https://www.ma-shops.com/"
_SEARCH_URL = "https://www.ma-shops.com/shops/search.php"


def _clean(text: str) -> str:
    """Colapsa los espacios en blanco de un texto ya sin entidades HTML."""
    return " ".join(text.split())


def _price_cents(raw: str) -> int | None:
    """Céntimos de un precio «385,00 EUR»; `None` si falta o no es EUR."""
    match = re.search(r"(?i)EUR", raw)
    if match is None:
        return None
    cleaned = re.sub(r"(?i)EUR", "", raw).strip()
    if not cleaned:
        return None
    try:
        return parse_eur(cleaned)
    except ValueError:
        return None


def _shop_name(shop) -> str | None:
    """Nombre de la tienda del anuncio, sin el código de país final."""
    name = _clean(shop.text())
    country_node = shop.css_first(".searchResultShopCountry")
    if country_node is not None:
        country = _clean(country_node.text())
        if country and name.endswith(country):
            name = name[: -len(country)].strip()
    return name or None


def _listing(article) -> Listing | None:
    """Un `Listing` del artículo; `None` si le falta id, título o url."""
    shop_id = (article.attributes.get("data-shop-id") or "").strip()
    item_id = (article.attributes.get("data-item-id") or "").strip()
    if not shop_id or not item_id:
        return None

    title_node = article.css_first(".searchResultTitleFull")
    title = _clean(title_node.text()) if title_node is not None else ""
    if not title:
        return None

    link = article.css_first('a[href*="item.php"]')
    href = link.attributes.get("href") if link is not None else None
    if not isinstance(href, str) or not href.strip():
        return None
    url = urljoin(_BASE, href.strip())

    price_node = article.css_first(".searchResultPrice .price")
    price_cents = _price_cents(price_node.text()) if price_node is not None else None

    shop_node = article.css_first(".searchResultShop")
    seller = _shop_name(shop_node) if shop_node is not None else None

    image_node = article.css_first("img.searchResultPicture")
    image_src = image_node.attributes.get("src") if image_node is not None else None
    image_url = (
        urljoin(_BASE, image_src.strip())
        if isinstance(image_src, str) and image_src.strip()
        else None
    )

    return Listing(
        listing_id=f"{shop_id}-{item_id}",
        title=title,
        url=url,
        price_cents=price_cents,
        image_url=image_url,
        seller=seller,
        is_auction=False,
        auction_ends_at=None,
        listed_at=None,
        numeric_id=None,
    )


def _next_page_cursor(tree: HTMLParser) -> str | None:
    """Número de página del enlace «Next» de la paginación, si lo hay."""
    pager = tree.css_first("nav.searchPager")
    if pager is None:
        return None
    for link in pager.css("a"):
        classes = (link.attributes.get("class") or "").split()
        rel = (link.attributes.get("rel") or "").split()
        aria = (link.attributes.get("aria-label") or "").strip().lower()
        if "isNext" not in classes and "next" not in rel and aria != "next":
            continue
        href = link.attributes.get("href") or ""
        pages = parse_qs(urlparse(href).query).get("page")
        if pages and pages[0]:
            return pages[0]
        data_page = (link.attributes.get("data-page") or "").strip()
        if data_page:
            return data_page
        text = _clean(link.text())
        if text.isdigit():
            return text
    return None


class MashopsSearch:
    """Implementación del protocolo `SearchSource` para MA-Shops."""

    id = "mashops"
    name = "MA-Shops"
    newest_first = False

    def request_for(self, query: SearchQuery, cursor: str | None) -> FetchRequest:
        params = [("searchstr", query.text), ("days_new", "14")]
        if cursor is not None:
            params.append(("page", cursor))
        return FetchRequest(f"{_SEARCH_URL}?{urlencode(params)}")

    def web_url(self, query: SearchQuery) -> str:
        return self.request_for(query, None).url

    def parse(
        self, status: int, text: str, url: str, fetched_at: datetime
    ) -> SearchPage:
        if status in (403, 429, 503) or detect_bot_wall(text) is not None:
            raise Blocked(f"MA-Shops ha pedido verificación: {url}")
        if status != 200:
            raise ParseError(f"MA-Shops respondió HTTP {status}: {url}")

        tree = HTMLParser(text)
        articles = tree.css("article.searchResult")
        recognized = tree.css_first('[name="searchstr"]') is not None
        if not articles:
            if not recognized:
                raise ParseError(
                    f"MA-Shops: no reconozco la página de búsqueda: {url}"
                )
            return SearchPage(listings=(), next_cursor=None, no_results=False)

        listings: list[Listing] = []
        for article in articles:
            listing = _listing(article)
            if listing is not None:
                listings.append(listing)
        if not listings:
            raise ParseError(
                f"MA-Shops: no entiendo ningún artículo de la búsqueda: {url}"
            )
        return SearchPage(
            listings=tuple(listings),
            next_cursor=_next_page_cursor(tree),
            no_results=False,
        )


SOURCE = MashopsSearch()
register(SOURCE)
