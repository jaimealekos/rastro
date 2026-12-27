"""Utilidades comunes de las tiendas con datos JSON-LD."""

import html as html_lib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

from selectolax.parser import HTMLParser

from rastro._vendor.webstalker.classify import detect_bot_wall
from rastro.fetchrequest import FetchRequest
from rastro.stores.base import (
    Blocked,
    ParseError,
    ProductNotFound,
    Snapshot,
    UnsupportedUrl,
    parse_decimal_price,
)

_AVAILABLE = frozenset({"InStock", "LimitedAvailability", "OnlineOnly"})


@dataclass(frozen=True)
class OfferData:
    """Datos de una oferta JSON-LD, ya normalizados."""

    price_cents: int | None
    available: bool
    currency: str | None
    seller: str | None


def plain_text(value: object) -> str:
    """Texto con entidades resueltas y espacios colapsados; vacío si no es texto."""
    if not isinstance(value, str):
        return ""
    return " ".join(html_lib.unescape(value).split())


def _flatten(data: object) -> Iterator[dict]:
    """Recorre listas y `@graph` y devuelve los objetos diccionario en orden."""
    if isinstance(data, list):
        for item in data:
            yield from _flatten(item)
    elif isinstance(data, dict):
        yield data
        graph = data.get("@graph")
        if isinstance(graph, (list, dict)):
            yield from _flatten(graph)


def iter_ld_objects(tree: HTMLParser) -> Iterator[dict]:
    """Objetos JSON-LD de la página; ignora los bloques rotos."""
    for node in tree.css('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.text())
        except (ValueError, TypeError):
            continue
        yield from _flatten(data)


def has_type(obj: dict, type_name: str) -> bool:
    """True si `@type` es ese nombre (texto o lista, sin distinguir mayúsculas)."""
    value = obj.get("@type")
    if isinstance(value, str):
        return value.lower() == type_name.lower()
    if isinstance(value, list):
        return any(
            isinstance(item, str) and item.lower() == type_name.lower()
            for item in value
        )
    return False


def find_object(
    tree: HTMLParser, type_name: str, *, key: str | None = None
) -> dict | None:
    """Primer objeto JSON-LD de ese tipo y, si se indica, con esa clave."""
    for obj in iter_ld_objects(tree):
        if has_type(obj, type_name) and (key is None or key in obj):
            return obj
    return None


def first_offer(offers: object) -> dict | None:
    """Primera oferta en diccionario de la forma que tenga `offers`."""
    if isinstance(offers, dict):
        return offers
    if isinstance(offers, list):
        for offer in offers:
            if isinstance(offer, dict):
                return offer
    return None


def _is_available(value: object) -> bool:
    """True si `availability` es una url http/https de los estados disponibles."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text.startswith(("http://", "https://")):
        return False
    token = text.rstrip("/").rsplit("/", 1)[-1]
    return token in _AVAILABLE


def _seller_name(value: object) -> str | None:
    """Nombre del vendedor de `seller`, o `None` si no lo da."""
    if isinstance(value, dict):
        value = value.get("name")
    if isinstance(value, str):
        return plain_text(value) or None
    return None


def extract_offer(offer: dict | None) -> OfferData:
    """Precio, disponibilidad, moneda y vendedor de una oferta JSON-LD."""
    if not isinstance(offer, dict):
        return OfferData(None, False, None, None)

    raw_currency = offer.get("priceCurrency")
    currency = (
        raw_currency.strip()
        if isinstance(raw_currency, str) and raw_currency.strip()
        else None
    )

    raw_price = offer.get("price")
    if raw_price is None:
        raw_price = offer.get("Price")
    price_cents: int | None = None
    if raw_price is not None and currency == "EUR":
        try:
            price_cents = parse_decimal_price(str(raw_price))
        except (ValueError, TypeError):
            price_cents = None

    available = price_cents is not None and _is_available(offer.get("availability"))
    if not available:
        price_cents = None

    return OfferData(
        price_cents=price_cents,
        available=available,
        currency=currency,
        seller=_seller_name(offer.get("seller")),
    )


def _first_image(value: object) -> str | None:
    """Texto de la primera imagen utilizable dentro de `image` de JSON-LD."""
    if isinstance(value, list):
        for item in value:
            found = _first_image(item)
            if found is not None:
                return found
        return None
    if isinstance(value, dict):
        for key in ("contentUrl", "url", "thumbnailUrl"):
            found = _first_image(value.get(key))
            if found is not None:
                return found
        return None
    if isinstance(value, str):
        return plain_text(value) or None
    return None


def absolute_url(base_url: str, value: object) -> str | None:
    """Url absoluta de una imagen JSON-LD, o `None` si no hay imagen."""
    candidate = _first_image(value)
    if candidate is None:
        return None
    try:
        return urljoin(base_url, candidate)
    except ValueError:
        return None


def check_status(store_name: str, status: int, html: str, url: str) -> None:
    """Lanza el error común según estado HTTP y muro anti-bots."""
    if status in (403, 429, 503) or detect_bot_wall(html) is not None:
        raise Blocked(f"{store_name} ha pedido verificación (HTTP {status}): {url}")
    if status in (404, 410):
        raise ProductNotFound(
            f"{store_name} dice que el producto no existe (HTTP {status}): {url}"
        )
    if status != 200:
        raise ParseError(f"{store_name} respondió HTTP {status}: {url}")


class JsonLdStore:
    """Base de las tiendas de ficha que publican sus datos en JSON-LD."""

    id = ""
    name = ""
    hosts: frozenset[str] = frozenset()
    product_type = "Product"

    def matches(self, url: str) -> bool:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        return (parsed.hostname or "").lower() in self.hosts

    def _unsupported(self, url: str) -> UnsupportedUrl:
        """Error común cuando el enlace no es la ficha de un producto."""
        return UnsupportedUrl(
            f"Ese enlace de {self.name} no es la ficha de un producto: {url}"
        )

    def request_for(self, url: str) -> FetchRequest:
        """Sin cabeceras ni credenciales propias: la url tal cual."""
        return FetchRequest(url)

    def _product(self, tree: HTMLParser) -> dict | None:
        """Objeto del producto con `offers` según el tipo de la tienda."""
        return find_object(tree, self.product_type, key="offers")

    def _select_offer(self, product: dict, url: str) -> dict | None:
        """Oferta principal del producto (nunca `priceSpecification` ni `addOn`)."""
        return first_offer(product.get("offers"))

    def parse(self, status: int, html: str, url: str) -> Snapshot:
        check_status(self.name, status, html, url)
        tree = HTMLParser(html)
        product = self._product(tree)
        if product is None:
            raise ParseError(f"No se reconoce la ficha de {self.name}: {url}")
        title = plain_text(product.get("name"))
        if not title:
            raise ParseError(
                f"No se reconoce el título en la ficha de {self.name}: {url}"
            )
        offer = self._select_offer(product, url)
        if offer is None:
            raise ParseError(f"La ficha de {self.name} no trae ninguna oferta: {url}")
        data = extract_offer(offer)
        return Snapshot(
            title=title,
            price_cents=data.price_cents,
            available=data.available,
            image_url=absolute_url(url, product.get("image")),
            seller=data.seller,
        )
