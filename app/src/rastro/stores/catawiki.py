"""Tienda Catawiki.com: enlaces de lote, respuesta HTTP y ficha de subasta."""

import json
import re
from datetime import datetime, timezone
from html import unescape
from urllib.parse import urlparse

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

_HOSTS = {"catawiki.com", "www.catawiki.com"}
_PATH_RE = re.compile(
    r"^/([a-z]{2}(?:-[a-z]{2})?)/l/(\d+)-([^/]+)/?$", re.IGNORECASE
)
_WHITESPACE_RE = re.compile(r"\s+")


def _unsupported(url: str) -> UnsupportedUrl:
    """Error común cuando el enlace no es la ficha de un lote."""
    return UnsupportedUrl(
        f"Ese enlace de Catawiki no es la ficha de un lote: {url}"
    )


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


def _price_cents(bidding: dict) -> int | None:
    """Céntimos de la puja actual o, si es null, de la puja inicial."""
    raw = bidding.get("localizedCurrentBidAmount")
    if raw is None:
        raw = bidding.get("localizedStartBidAmount")
    if raw is None:
        return None
    try:
        return parse_decimal_price(str(raw))
    except (ValueError, TypeError):
        return None


def _currency(page_props: dict) -> str | None:
    """Moneda en la que Catawiki da los importes; `None` si no la dice."""
    user_data = page_props.get("userData")
    return user_data.get("currencyCode") if isinstance(user_data, dict) else None


def _auction_end(bidding: dict) -> datetime | None:
    """Fin de la subasta desde milisegundos epoch, en UTC; `None` si falta."""
    raw = bidding.get("biddingEndTime")
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return None
    try:
        return datetime.fromtimestamp(raw / 1000, tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _seller_name(details: dict) -> str | None:
    """Nombre del vendedor de `lotDetailsData.sellerInfo`; `None` si falta."""
    info = details.get("sellerInfo")
    if not isinstance(info, dict):
        return None
    name = _clean_text(info.get("sellerName"))
    return name or None


class CatawikiStore:
    """Implementación del protocolo `Store` para Catawiki.com."""

    id = "catawiki"
    name = "Catawiki"

    def matches(self, url: str) -> bool:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        if (parsed.hostname or "").lower() not in _HOSTS:
            return False
        return _PATH_RE.match(parsed.path) is not None

    def canonical_url(self, url: str) -> str:
        if not self.matches(url):
            raise _unsupported(url)
        match = _PATH_RE.match(urlparse(url).path)
        assert match is not None
        lot_id, slug = match.group(2), match.group(3)
        return f"https://www.catawiki.com/es/l/{lot_id}-{slug}"

    def request_for(self, url: str) -> FetchRequest:
        """Sin cabeceras ni credenciales propias: la url tal cual."""
        return FetchRequest(url)

    def parse(self, status: int, html: str, url: str) -> Snapshot:
        if status in (403, 429, 503) or detect_bot_wall(html) is not None:
            raise Blocked("catawiki ha pedido verificación")
        if status in (404, 410):
            raise ProductNotFound(
                f"Catawiki dice que el lote no existe (HTTP {status}): {url}"
            )
        if status != 200:
            raise ParseError(f"catawiki respondió HTTP {status}: {url}")

        page_props = _page_props(html)
        if page_props is None:
            raise ParseError(
                "No encuentro los datos del lote en la ficha de Catawiki; "
                f"puede que hayan cambiado la página: {url}"
            )
        details = page_props.get("lotDetailsData")
        bidding = page_props.get("biddingBlockResponse")
        if not isinstance(details, dict) or not isinstance(bidding, dict):
            raise ParseError(
                "No encuentro los datos del lote en la ficha de Catawiki; "
                f"puede que hayan cambiado la página: {url}"
            )
        title = _clean_text(details.get("lotTitle"))
        if not title:
            raise ParseError(
                "No encuentro el título en la ficha de Catawiki; "
                f"puede que hayan cambiado la página: {url}"
            )

        currency = _currency(page_props)
        if currency not in (None, "EUR"):
            raise ParseError(
                f"Catawiki ha dado los importes en {currency}, no en euros: {url}"
            )

        closed = bool(bidding.get("closed")) or bool(details.get("isClosed"))
        price_cents = None if closed else _price_cents(bidding)
        return Snapshot(
            title=title,
            price_cents=price_cents,
            available=not closed and price_cents is not None,
            image_url=None,
            auction_ends_at=_auction_end(bidding),
            seller=_seller_name(details),
        )


STORE = CatawikiStore()
register(STORE)
