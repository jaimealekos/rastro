"""Tienda MA-Shops: enlaces, petición HTTP y ficha de artículo."""

from urllib.parse import parse_qs, urljoin, urlparse

from selectolax.parser import HTMLParser

from rastro._vendor.webstalker.classify import detect_bot_wall
from rastro.fetchrequest import FetchRequest
from rastro.stores import register
from rastro.stores.base import (
    Blocked,
    ParseError,
    ProductNotFound,
    Snapshot,
    UnsupportedUrl,
    parse_decimal_price,
)

_HOSTS = {"ma-shops.com", "www.ma-shops.com"}
_BASE = "https://www.ma-shops.com/"
_IN_STOCK = ("InStock", "LimitedAvailability", "OnlineOnly")


def _unsupported(url: str) -> UnsupportedUrl:
    """Error común cuando el enlace no es la ficha de un artículo."""
    return UnsupportedUrl(
        f"Ese enlace de MA-Shops no es la ficha de un artículo: {url}"
    )


def _clean(text: str) -> str:
    return " ".join(text.split())


def _price_cents(tree: HTMLParser) -> int | None:
    """Céntimos del `meta[itemprop=price]` si está en EUR."""
    meta = tree.css_first('meta[itemprop="price"]')
    if meta is None:
        return None
    raw = (meta.attributes.get("content") or "").strip()
    if not raw:
        return None
    currency_node = tree.css_first('[itemprop="priceCurrency"]')
    currency = ""
    if currency_node is not None:
        currency = (
            currency_node.attributes.get("content") or currency_node.text() or ""
        ).strip()
    if currency.upper() != "EUR":
        return None
    try:
        return parse_decimal_price(raw)
    except ValueError:
        return None


def _meta_content(tree: HTMLParser, prop: str) -> str:
    meta = tree.css_first(f'meta[property="{prop}"]')
    if meta is None:
        return ""
    return (meta.attributes.get("content") or "").strip()


class MashopsStore:
    """Implementación del protocolo `Store` para ma-shops.com."""

    id = "mashops"
    name = "MA-Shops"

    def matches(self, url: str) -> bool:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        return (parsed.hostname or "").lower() in _HOSTS

    def canonical_url(self, url: str) -> str:
        if not self.matches(url):
            raise _unsupported(url)
        parsed = urlparse(url)
        segments = parsed.path.strip("/").split("/")
        if len(segments) != 2 or segments[1].lower() != "item.php" or not segments[0]:
            raise _unsupported(url)
        ids = parse_qs(parsed.query).get("id") or []
        if len(ids) != 1 or not ids[0].isdigit():
            raise _unsupported(url)
        return f"https://www.ma-shops.com/{segments[0]}/item.php?id={ids[0]}"

    def request_for(self, url: str) -> FetchRequest:
        """Sin cabeceras ni credenciales propias: la url tal cual."""
        return FetchRequest(url)

    def parse(self, status: int, html: str, url: str) -> Snapshot:
        if status in (403, 429, 503) or detect_bot_wall(html) is not None:
            raise Blocked(f"MA-Shops ha pedido verificación: {url}")
        if status in (404, 410):
            raise ProductNotFound(
                f"MA-Shops dice que el artículo no existe (HTTP {status}): {url}"
            )
        if status != 200:
            raise ParseError(f"MA-Shops respondió HTTP {status}: {url}")

        tree = HTMLParser(html)
        title_node = tree.css_first("h1#itemTitle")
        title = _clean(title_node.text()) if title_node is not None else ""
        if not title:
            raise ParseError(
                f"MA-Shops: no encuentro el título en la ficha: {url}"
            )

        price_cents = _price_cents(tree)
        availability = tree.css_first('link[itemprop="availability"]')
        href = availability.attributes.get("href") if availability is not None else ""
        in_stock = isinstance(href, str) and any(
            href.strip().endswith(status_name) for status_name in _IN_STOCK
        )
        available = in_stock and price_cents is not None
        if not available:
            price_cents = None

        image_content = _meta_content(tree, "og:image")
        image_url = (
            urljoin(_BASE, image_content) if image_content else None
        )

        seller_node = tree.css_first('[itemprop="seller"] [itemprop="name"]')
        seller = _clean(seller_node.text()) if seller_node is not None else ""
        seller = seller or None

        return Snapshot(
            title=title,
            price_cents=price_cents,
            available=available,
            image_url=image_url,
            seller=seller,
        )


STORE = MashopsStore()
register(STORE)
