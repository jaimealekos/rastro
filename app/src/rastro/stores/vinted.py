"""Tienda Vinted: enlaces, petición HTTP y ficha de artículo."""

import html as html_lib
import json
import re
from urllib.parse import urljoin, urlparse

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

_HOSTS = {"vinted.es", "www.vinted.es"}
_BASE = "https://www.vinted.es/"
_NEXT_F = "self.__next_f.push([1,"


def _unsupported(url: str) -> UnsupportedUrl:
    """Error común cuando el enlace no es la ficha de un artículo."""
    return UnsupportedUrl(
        f"Ese enlace de Vinted no es la ficha de un artículo: {url}"
    )


def _next_f_text(text: str) -> str:
    """Decodifica las cadenas de `self.__next_f.push([1,"..."])` y las une."""
    decoder = json.JSONDecoder()
    chunks: list[str] = []
    pos = 0
    while True:
        index = text.find(_NEXT_F, pos)
        if index < 0:
            break
        start = index + len(_NEXT_F)
        while start < len(text) and text[start].isspace():
            start += 1
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            pos = start + 1
            continue
        if isinstance(value, str):
            chunks.append(value)
        pos = end
    return "".join(chunks)


def _iter_ld_objects(tree: HTMLParser):
    """Recorre los objetos JSON-LD válidos, incluidas listas y `@graph`."""
    for node in tree.css('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.text())
        except (ValueError, TypeError):
            continue
        yield from _walk_ld(data)


def _walk_ld(data):
    if isinstance(data, list):
        for item in data:
            yield from _walk_ld(item)
    elif isinstance(data, dict):
        yield data
        graph = data.get("@graph")
        if isinstance(graph, list):
            for item in graph:
                yield from _walk_ld(item)


def _is_product(obj: dict) -> bool:
    type_value = obj.get("@type")
    if isinstance(type_value, str):
        return type_value.lower() == "product"
    if isinstance(type_value, list):
        return any(
            isinstance(item, str) and item.lower() == "product"
            for item in type_value
        )
    return False


def _product_from_tree(tree: HTMLParser) -> dict | None:
    for obj in _iter_ld_objects(tree):
        if _is_product(obj):
            return obj
    return None


def _clean_title(raw: object) -> str:
    """Título con entidades resueltas y espacios colapsados."""
    if not isinstance(raw, str):
        return ""
    return " ".join(html_lib.unescape(raw).split())


def _price_cents(product: dict) -> int | None:
    """Céntimos de la oferta del producto si está en EUR; si no, `None`."""
    offers = product.get("offers")
    if isinstance(offers, dict):
        candidates = [offers]
    elif isinstance(offers, list):
        candidates = offers
    else:
        candidates = []
    offer = next((item for item in candidates if isinstance(item, dict)), None)
    if offer is None:
        return None
    price = offer.get("price")
    if price is None or isinstance(price, bool):
        return None
    if offer.get("priceCurrency") != "EUR":
        return None
    try:
        return parse_decimal_price(str(price))
    except (ValueError, TypeError):
        return None


def _meta_content(tree: HTMLParser, prop: str) -> str:
    meta = tree.css_first(f'meta[property="{prop}"]')
    if meta is None:
        return ""
    return (meta.attributes.get("content") or "").strip()


def _image_url(product: dict, tree: HTMLParser) -> str | None:
    raw = product.get("image")
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if isinstance(raw, dict):
        raw = raw.get("url")
    if isinstance(raw, str) and raw.strip():
        return urljoin(_BASE, raw.strip())
    fallback = _meta_content(tree, "og:image")
    return urljoin(_BASE, fallback) if fallback else None


def _extract_item_id(url: str) -> str | None:
    match = re.search(r"/items/(\d+)", urlparse(url).path)
    return match.group(1) if match else None


def _is_closed(joined: str, item_id: str | None) -> bool:
    """True si el vuelo de datos marca `is_closed: true` para ese `item_id`."""
    if not joined or not item_id:
        return False
    item = re.escape(item_id)
    patterns = (
        rf'"is_closed"\s*:\s*true(?=[^{{}}]{{0,600}}"item_id"\s*:\s*"?{item}"?(?!\d))',
        rf'"item_id"\s*:\s*"?{item}"?(?!\d)(?=[^{{}}]{{0,600}}"is_closed"\s*:\s*true)',
    )
    return any(re.search(pattern, joined) for pattern in patterns)


class VintedStore:
    """Implementación del protocolo `Store` para vinted.es."""

    id = "vinted"
    name = "Vinted"

    def matches(self, url: str) -> bool:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        return (parsed.hostname or "").lower() in _HOSTS

    def canonical_url(self, url: str) -> str:
        if not self.matches(url):
            raise _unsupported(url)
        segments = urlparse(url).path.strip("/").split("/")
        if len(segments) != 2 or segments[0].lower() != "items":
            raise _unsupported(url)
        match = re.match(r"^(\d+)(?:-.+)?$", segments[1])
        if match is None:
            raise _unsupported(url)
        return f"https://www.vinted.es/items/{match.group(1)}"

    def request_for(self, url: str) -> FetchRequest:
        """Sin cabeceras ni credenciales propias: la url tal cual."""
        return FetchRequest(url)

    def parse(self, status: int, html: str, url: str) -> Snapshot:
        if status in (403, 429, 503) or detect_bot_wall(html) is not None:
            raise Blocked(f"Vinted ha pedido verificación: {url}")
        if status in (404, 410):
            raise ProductNotFound(
                f"Vinted dice que el artículo no existe (HTTP {status}): {url}"
            )
        if status != 200:
            raise ParseError(f"Vinted respondió HTTP {status}: {url}")

        tree = HTMLParser(html)
        product = _product_from_tree(tree)
        if product is None:
            raise ParseError(
                f"Vinted: no encuentro los datos del producto en la ficha: {url}"
            )
        title = _clean_title(product.get("name"))
        if not title:
            raise ParseError(
                f"Vinted: no encuentro el título en la ficha: {url}"
            )

        flight_text = _next_f_text(html)
        if '"is_closed"' not in flight_text:
            raise ParseError(
                f"Vinted: la ficha no dice si el artículo sigue a la venta: {url}"
            )
        price_cents = _price_cents(product)
        closed = _is_closed(flight_text, _extract_item_id(url))
        if closed:
            price_cents = None
        available = not closed and price_cents is not None

        return Snapshot(
            title=title,
            price_cents=price_cents,
            available=available,
            image_url=_image_url(product, tree),
        )


STORE = VintedStore()
register(STORE)
