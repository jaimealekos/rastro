"""Tienda de precio ebay.es por la API Browse oficial (`get_item_by_legacy_id`)."""

import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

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

_HOSTS = {"www.ebay.es", "ebay.es"}
_ITEM_RE = re.compile(r"^/itm/(?:[^/]+/)?(\d+)/?$")
_GET_ITEM = "https://api.ebay.com/buy/browse/v1/item/get_item_by_legacy_id"


def _unsupported(url: str) -> UnsupportedUrl:
    """Error común cuando el enlace no es la ficha de un artículo."""
    return UnsupportedUrl(f"Ese enlace de ebay no es la ficha de un artículo: {url}")


def _item_id(url: str) -> str | None:
    """Dígitos del id del artículo en la ruta, o `None` si no es una ficha."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if (parsed.hostname or "").lower() not in _HOSTS:
        return None
    match = _ITEM_RE.match(parsed.path)
    return match.group(1) if match is not None else None


def _variation_id(url: str) -> str | None:
    """Dígitos de `var` en la consulta; `None` si falta, no son cifras o es 0 (sin variación)."""
    values = parse_qs(urlparse(url).query).get("var") or []
    if values and re.fullmatch(r"[0-9]+", values[0]) and int(values[0]) > 0:
        return values[0]
    return None


def _datetime(raw: object) -> datetime | None:
    """Fecha ISO 8601 de la API (con `Z`) a `datetime` con zona; `None` si falta."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _price_cents(item: dict, is_auction: bool, url: str) -> int | None:
    """Céntimos de la puja actual en subasta o del precio; `None` si no hay."""
    price = item.get("currentBidPrice") if is_auction else None
    if not isinstance(price, dict) or price.get("value") is None:
        price = item.get("price")
    if not isinstance(price, dict) or price.get("value") is None:
        return None
    currency = price.get("currency")
    if currency is not None and currency != "EUR":
        raise ParseError(
            f"eBay da el precio en {currency}: Rastro solo trabaja en euros ({url})"
        )
    try:
        return parse_decimal_price(str(price["value"]))
    except ValueError:
        return None


def _image_url(item: dict) -> str | None:
    """Imagen del artículo; `None` si no la hay."""
    image = item.get("image")
    if not isinstance(image, dict):
        return None
    url = image.get("imageUrl")
    return url if isinstance(url, str) else None


def _seller(item: dict) -> str | None:
    """Nombre del vendedor; `None` si no viene."""
    seller = item.get("seller")
    if not isinstance(seller, dict):
        return None
    username = seller.get("username")
    return username if isinstance(username, str) else None


def _available(
    item: dict, price_cents: int | None, auction_ends_at: datetime | None
) -> bool:
    """True si hay precio, no está agotado y la subasta no ha terminado."""
    if price_cents is None:
        return False
    availabilities = item.get("estimatedAvailabilities")
    if isinstance(availabilities, list) and availabilities:
        first = availabilities[0]
        if (
            isinstance(first, dict)
            and first.get("estimatedAvailabilityStatus") == "OUT_OF_STOCK"
        ):
            return False
    if auction_ends_at is not None and auction_ends_at <= datetime.now(timezone.utc):
        return False
    return True


class EbayStore:
    """Implementación del protocolo `Store` para ebay.es."""

    id = "ebay"
    name = "eBay.es"

    def matches(self, url: str) -> bool:
        return _item_id(url) is not None

    def canonical_url(self, url: str) -> str:
        item_id = _item_id(url)
        if item_id is None:
            raise _unsupported(url)
        canonical = f"https://www.ebay.es/itm/{item_id}"
        variation_id = _variation_id(url)
        if variation_id is not None:
            canonical += f"?var={variation_id}"
        return canonical

    def request_for(self, url: str) -> FetchRequest:
        item_id = _item_id(url)
        if item_id is None:
            raise _unsupported(url)
        params = f"legacy_item_id={item_id}"
        variation_id = _variation_id(url)
        if variation_id is not None:
            params += f"&legacy_variation_id={variation_id}"
        return FetchRequest(f"{_GET_ITEM}?{params}", auth="ebay")

    def parse(self, status: int, text: str, url: str) -> Snapshot:
        if status in (404, 410):
            raise ProductNotFound(
                f"ebay dice que el artículo no existe (HTTP {status}): {url}"
            )
        if status in (429, 503):
            raise Blocked("eBay ha bloqueado la petición")
        if status in (401, 403):
            raise ParseError(f"eBay rechazó la petición (estado {status})")
        if status != 200:
            raise ParseError(f"eBay respondió HTTP {status}")

        try:
            item = json.loads(text)
        except (ValueError, TypeError):
            raise ParseError(
                "No encuentro los datos del artículo en la respuesta de ebay; "
                f"puede que hayan cambiado la API: {url}"
            )
        title = item.get("title") if isinstance(item, dict) else None
        if not isinstance(title, str) or not title.strip():
            raise ParseError(
                "No encuentro el título en la respuesta de ebay; "
                f"puede que hayan cambiado la API: {url}"
            )

        options = item.get("buyingOptions")
        is_auction = isinstance(options, list) and "AUCTION" in options
        auction_ends_at = _datetime(item.get("itemEndDate")) if is_auction else None
        price_cents = _price_cents(item, is_auction, url)
        available = _available(item, price_cents, auction_ends_at)
        return Snapshot(
            title=title.strip(),
            price_cents=price_cents if available else None,
            available=available,
            image_url=_image_url(item),
            auction_ends_at=auction_ends_at,
            seller=_seller(item),
        )


STORE = EbayStore()
register(STORE)
