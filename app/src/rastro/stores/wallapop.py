"""Tienda de precio es.wallapop.com: enlaces de artículo y ficha (`__NEXT_DATA__`)."""

import json
import re
from urllib.parse import urlparse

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

_HOSTS = {"es.wallapop.com", "wallapop.com"}
_ITEM_RE = re.compile(r"^/item/[^/]+/?$")
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def _unsupported(url: str) -> UnsupportedUrl:
    """Error común cuando el enlace no es la ficha de un artículo."""
    return UnsupportedUrl(f"Ese enlace de wallapop no es la ficha de un artículo: {url}")


def _item_from_html(html: str) -> dict | None:
    """Objeto `props.pageProps.item` del `__NEXT_DATA__`; `None` si no está."""
    match = _NEXT_DATA_RE.search(html)
    if match is None:
        return None
    try:
        data = json.loads(match.group(1))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    props = data.get("props")
    page_props = props.get("pageProps") if isinstance(props, dict) else None
    item = page_props.get("item") if isinstance(page_props, dict) else None
    return item if isinstance(item, dict) else None


def _title(item: dict, url: str) -> str:
    """Título de `title.original`; si falta, la ficha no se reconoce."""
    raw = item.get("title")
    title = raw.get("original") if isinstance(raw, dict) else raw
    if not isinstance(title, str) or not title.strip():
        raise ParseError(
            "No encuentro el título en la ficha de wallapop; "
            f"puede que hayan cambiado la página: {url}"
        )
    return title.strip()


def _price_cents(item: dict, url: str) -> int | None:
    """Céntimos de `price.cash.amount`; `None` si falta o no es válido."""
    price = item.get("price")
    cash = price.get("cash") if isinstance(price, dict) else None
    if not isinstance(cash, dict):
        return None
    currency = cash.get("currency")
    if currency is not None and currency != "EUR":
        raise ParseError(
            f"wallapop da el precio en {currency}: Rastro solo trabaja en euros ({url})"
        )
    amount = cash.get("amount")
    if amount is None:
        return None
    try:
        return parse_decimal_price(str(amount))
    except ValueError:
        return None


def _image_url(item: dict) -> str | None:
    """Url mediana de la primera imagen; la que haya si no hay mediana."""
    images = item.get("images")
    if not isinstance(images, list) or not images:
        return None
    first = images[0]
    urls = first.get("urls") if isinstance(first, dict) else None
    if not isinstance(urls, dict):
        return None
    return urls.get("medium") or urls.get("small") or urls.get("big")


class WallapopStore:
    """Implementación del protocolo `Store` para es.wallapop.com."""

    id = "wallapop"
    name = "Wallapop"

    def matches(self, url: str) -> bool:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        if (parsed.hostname or "").lower() not in _HOSTS:
            return False
        return _ITEM_RE.match(parsed.path) is not None

    def canonical_url(self, url: str) -> str:
        if not self.matches(url):
            raise _unsupported(url)
        slug = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
        return f"https://es.wallapop.com/item/{slug}"

    def request_for(self, url: str) -> FetchRequest:
        """Sin cabeceras ni credenciales propias: la url tal cual."""
        return FetchRequest(url)

    def parse(self, status: int, html: str, url: str) -> Snapshot:
        if status in (404, 410):
            raise ProductNotFound(
                f"wallapop dice que el artículo no existe (HTTP {status}): {url}"
            )
        if status in (403, 429, 503) or detect_bot_wall(html) is not None:
            raise Blocked("wallapop ha pedido verificación")
        if status != 200:
            raise Blocked(f"wallapop respondió HTTP {status}")

        item = _item_from_html(html)
        if item is None:
            raise ParseError(
                "No encuentro los datos del artículo en la ficha de wallapop; "
                f"puede que hayan cambiado la página: {url}"
            )

        flags = item.get("flags")
        flags = flags if isinstance(flags, dict) else {}
        gone = bool(flags.get("sold")) or bool(flags.get("expired"))
        price_cents = None if gone else _price_cents(item, url)
        return Snapshot(
            title=_title(item, url),
            price_cents=price_cents,
            available=not gone and price_cents is not None,
            image_url=_image_url(item),
            seller=item.get("userId"),
        )


STORE = WallapopStore()
register(STORE)
