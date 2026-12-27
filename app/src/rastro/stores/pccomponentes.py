"""Tienda PcComponentes.com: enlaces, respuesta HTTP y ficha de producto."""

import json
import re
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

_HOSTS = {"pccomponentes.com", "www.pccomponentes.com"}
_SEGMENT_RE = re.compile(r"^[a-z0-9-]+$")
_RESERVED = {
    "",
    "categorias",
    "buscar",
    "ofertas",
    "marcas",
    "login",
    "cart",
    "carrito",
}
_TITLE_SUFFIX = " | PcComponentes.com"
_CLOUDFLARE_MESSAGE = "PcComponentes (Cloudflare) ha pedido verificación"


def _unsupported(url: str) -> UnsupportedUrl:
    """Error común cuando el enlace no es la ficha de un producto."""
    return UnsupportedUrl(
        f"Ese enlace de PcComponentes no es la ficha de un producto: {url}"
    )


def _meta_content(tree: HTMLParser, prop: str) -> str:
    """`content` de la meta de Open Graph indicada; cadena vacía si no está."""
    meta = tree.css_first(f'meta[property="{prop}"]')
    if meta is None:
        return ""
    return (meta.attributes.get("content") or "").strip()


def _iter_ld_objects(tree: HTMLParser):
    """Recorre los objetos de todos los bloques JSON-LD válidos, en orden."""
    for node in tree.css('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.text())
        except (ValueError, TypeError):
            continue
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    yield item
        elif isinstance(data, dict):
            yield data


def _product_from_tree(tree: HTMLParser) -> dict | None:
    """Primer objeto JSON-LD de tipo `product` con clave `offers`."""
    for obj in _iter_ld_objects(tree):
        type_value = obj.get("@type")
        if (
            isinstance(type_value, str)
            and type_value.lower() == "product"
            and "offers" in obj
        ):
            return obj
    return None


def _offered_by_pccomponentes(offer: dict) -> bool:
    """True si la oferta la vende PcComponentes (sin distinguir mayúsculas)."""
    by = offer.get("offeredBy")
    name = by.get("name") if isinstance(by, dict) else None
    return isinstance(name, str) and name.strip().lower() == "pccomponentes"


def _extract_offer(offer: dict | None) -> tuple[int | None, bool]:
    """Precio en céntimos y disponibilidad de la oferta elegida."""
    price_cents: int | None = None
    if offer is not None and offer.get("price") is not None:
        try:
            price_cents = parse_decimal_price(str(offer["price"]))
        except ValueError:
            price_cents = None
    availability = offer.get("availability") if offer is not None else None
    available = (
        isinstance(availability, str)
        and (
            availability.endswith("InStock")
            or availability.endswith("LimitedAvailability")
        )
        and price_cents is not None
    )
    if not available:
        price_cents = None
    return price_cents, available


def _extract_title(product: dict, tree: HTMLParser, url: str) -> str:
    """Nombre del producto o `og:title` sin el sufijo de la tienda."""
    title = product.get("name")
    title = title.strip() if isinstance(title, str) else ""
    if not title:
        content = _meta_content(tree, "og:title")
        if content.endswith(_TITLE_SUFFIX):
            content = content[: -len(_TITLE_SUFFIX)].rstrip()
        title = content
    if not title:
        raise ParseError(
            "No encuentro el título en la ficha de PcComponentes; "
            f"puede que hayan cambiado la página: {url}"
        )
    return title


def _extract_image(product: dict, tree: HTMLParser) -> str | None:
    """Imagen del producto o, si no, `og:image`; `None` si no hay ninguna."""
    raw = product.get("image")
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if isinstance(raw, dict):
        raw = raw.get("url")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return _meta_content(tree, "og:image") or None


class PcComponentesStore:
    """Implementación del protocolo `Store` para PcComponentes.com."""

    id = "pccomponentes"
    name = "PcComponentes"

    def matches(self, url: str) -> bool:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        return (parsed.hostname or "").lower() in _HOSTS

    def canonical_url(self, url: str) -> str:
        if not self.matches(url):
            raise _unsupported(url)
        segment = urlparse(url).path.strip("/").lower()
        if segment in _RESERVED or not _SEGMENT_RE.match(segment):
            raise _unsupported(url)
        return f"https://www.pccomponentes.com/{segment}"

    def request_for(self, url: str) -> FetchRequest:
        """Sin cabeceras ni credenciales propias: la url tal cual."""
        return FetchRequest(url)

    def _pick_offer(self, candidates: list, target_url: str) -> dict | None:
        """Primera oferta de PcComponentes o, si no, la de url canónica igual."""
        valid = [offer for offer in candidates if isinstance(offer, dict)]
        for offer in valid:
            if _offered_by_pccomponentes(offer):
                return offer
        for offer in valid:
            offer_url = offer.get("url")
            if not isinstance(offer_url, str) or not offer_url:
                continue
            try:
                if self.canonical_url(offer_url) == target_url:
                    return offer
            except UnsupportedUrl:
                continue
        return None

    def _choose_offer(self, offers, target_url: str) -> dict | None:
        """Oferta elegida según la forma de `offers`; `None` si no hay ninguna."""
        if isinstance(offers, list):
            return self._pick_offer(offers, target_url)
        if isinstance(offers, dict):
            if "price" in offers:
                return offers
            sub = offers.get("offers")
            if isinstance(sub, list):
                candidates = sub
            elif isinstance(sub, dict):
                candidates = [sub]
            else:
                candidates = []
            picked = self._pick_offer(candidates, target_url)
            if picked is not None:
                return picked
            if offers.get("lowPrice") is not None:
                return {
                    "price": offers["lowPrice"],
                    "availability": "https://schema.org/InStock",
                }
        return None

    def parse(self, status: int, html: str, url: str) -> Snapshot:
        if status in (404, 410):
            raise ProductNotFound(
                f"PcComponentes dice que el producto no existe (HTTP {status}): {url}"
            )
        tree = HTMLParser(html)
        title_node = tree.css_first("title")
        page_title = title_node.text() if title_node is not None else ""
        if (
            status in (403, 429, 503)
            or "Just a moment" in page_title
            or detect_bot_wall(html) == "cloudflare"
        ):
            raise Blocked(_CLOUDFLARE_MESSAGE)
        if status != 200:
            raise Blocked(f"PcComponentes respondió HTTP {status}")

        product = _product_from_tree(tree)
        if product is None:
            raise ParseError(
                "No encuentro los datos del producto en la ficha de PcComponentes; "
                f"puede que hayan cambiado la página: {url}"
            )

        offer = self._choose_offer(product.get("offers"), self.canonical_url(url))
        price_cents, available = _extract_offer(offer)
        title = _extract_title(product, tree, url)
        image_url = _extract_image(product, tree)

        return Snapshot(
            title=title,
            price_cents=price_cents,
            available=available,
            image_url=image_url,
        )


STORE = PcComponentesStore()
register(STORE)
