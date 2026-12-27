"""Tienda todocoleccion.net: enlaces de lote, respuesta HTTP y ficha de producto."""

import json
import re
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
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
from rastro.stores.jsonld import first_offer

_HOSTS = {"todocoleccion.net", "www.todocoleccion.net"}
_LOTE_RE = re.compile(r"~x\d+")
_DURATION_DAY_RE = re.compile(r"(\d+)\s*d")
_DURATION_HOUR_RE = re.compile(r"(\d+)\s*h")
_DURATION_MINUTE_RE = re.compile(r"(\d+)\s*m")
_MODALITY_SUBASTA_RE = re.compile(r'"modalidad"\s*:\s*"subasta"')
_SELLER_RE = re.compile(r"/usuario/valoraciones/([^/\"'#?\s]+)/vendedor")
_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}


def utc_now() -> datetime:
    """Hora actual en UTC con zona."""
    return datetime.now(timezone.utc)


def _unsupported(url: str) -> UnsupportedUrl:
    """Error común cuando el enlace no es la ficha de un lote."""
    return UnsupportedUrl(
        f"Ese enlace de todocoleccion no es la ficha de un lote: {url}"
    )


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
    """Primer objeto JSON-LD de tipo `Product` con clave `offers`."""
    for obj in _iter_ld_objects(tree):
        type_value = obj.get("@type")
        if (
            isinstance(type_value, str)
            and type_value.lower() == "product"
            and "offers" in obj
        ):
            return obj
    return None


def _extract_offer(offer: dict | None) -> tuple[int | None, bool]:
    """Precio en céntimos y disponibilidad de la oferta."""
    if offer is None:
        return None, False
    price_cents: int | None = None
    if offer.get("price") is not None:
        try:
            price_cents = parse_decimal_price(str(offer["price"]))
        except ValueError:
            price_cents = None
    availability = offer.get("availability")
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


def _extract_name(product: dict, url: str) -> str:
    """Nombre del producto; si falta, la ficha no se reconoce."""
    name = product.get("name")
    title = name.strip() if isinstance(name, str) else ""
    if not title:
        raise ParseError(
            "No encuentro el título en la ficha de todocoleccion; "
            f"puede que hayan cambiado la página: {url}"
        )
    return title


def _extract_image(product: dict) -> str | None:
    """Imagen del producto; `None` si no hay ninguna."""
    raw = product.get("image")
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if isinstance(raw, dict):
        raw = raw.get("url")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _parse_duration(text: str) -> timedelta | None:
    """Duración de «Xd Yh Zm»; `None` si el texto no trae ninguna unidad."""
    days = _DURATION_DAY_RE.search(text)
    hours = _DURATION_HOUR_RE.search(text)
    minutes = _DURATION_MINUTE_RE.search(text)
    if days is None and hours is None and minutes is None:
        return None
    return timedelta(
        days=int(days.group(1)) if days else 0,
        hours=int(hours.group(1)) if hours else 0,
        minutes=int(minutes.group(1)) if minutes else 0,
    )


def _parse_auction_end(text: str) -> datetime | None:
    """Fecha inglesa «October, 17 2026 19:28:00 +0200» sin depender del locale."""
    match = re.match(
        r"([A-Za-z]+),\s*(\d{1,2})\s+(\d{4})\s+"
        r"(\d{1,2}):(\d{2}):(\d{2})\s+([+-])(\d{2})(\d{2})",
        text.strip(),
    )
    if match is None:
        return None
    month = _MONTHS.get(match.group(1).lower())
    if month is None:
        return None
    offset = timedelta(hours=int(match.group(8)), minutes=int(match.group(9)))
    if match.group(7) == "-":
        offset = -offset
    return datetime(
        int(match.group(3)),
        month,
        int(match.group(2)),
        int(match.group(4)),
        int(match.group(5)),
        int(match.group(6)),
        tzinfo=timezone(offset),
    )


def _seller_from_html(html: str) -> str | None:
    """Vendedor del lote; el que más veces aparece, y a igualdad el primero."""
    matches = _SELLER_RE.findall(html)
    if not matches:
        return None
    return Counter(matches).most_common(1)[0][0]


class TodocoleccionStore:
    """Implementación del protocolo `Store` para todocoleccion.net."""

    id = "todocoleccion"
    name = "todocoleccion"

    def __init__(self, clock: Callable[[], datetime] = utc_now) -> None:
        self._clock = clock

    def matches(self, url: str) -> bool:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        if (parsed.hostname or "").lower() not in _HOSTS:
            return False
        return _LOTE_RE.search(parsed.path) is not None

    def canonical_url(self, url: str) -> str:
        if not self.matches(url):
            raise _unsupported(url)
        path = urlparse(url).path
        return f"https://www.todocoleccion.net{path}"

    def request_for(self, url: str) -> FetchRequest:
        """Sin cabeceras ni credenciales propias: la url tal cual."""
        return FetchRequest(url)

    def _auction_end(self, html: str, tree: HTMLParser) -> datetime | None:
        """Fin de la subasta si el `dataLayer` la marca; `None` en venta directa."""
        if _MODALITY_SUBASTA_RE.search(html) is None:
            return None
        clock_node = tree.css_first("#textoreloj") or tree.css_first(".js-textoreloj")
        if clock_node is None:
            return None
        duration = _parse_duration(clock_node.text())
        if duration is None:
            return None
        return self._clock() + duration

    def parse(self, status: int, html: str, url: str) -> Snapshot:
        if status in (404, 410):
            raise ProductNotFound(
                f"todocoleccion dice que el lote no existe (HTTP {status}): {url}"
            )
        if detect_bot_wall(html) is not None:
            raise Blocked("todocoleccion ha pedido verificación")
        if status != 200:
            raise Blocked(f"todocoleccion respondió HTTP {status}")

        tree = HTMLParser(html)
        product = _product_from_tree(tree)
        if product is None:
            raise ParseError(
                "No encuentro los datos del lote en la ficha de todocoleccion; "
                f"puede que hayan cambiado la página: {url}"
            )

        price_cents, available = _extract_offer(first_offer(product.get("offers")))
        return Snapshot(
            title=_extract_name(product, url),
            price_cents=price_cents,
            available=available,
            image_url=_extract_image(product),
            auction_ends_at=self._auction_end(html, tree),
            seller=_seller_from_html(html),
        )


STORE = TodocoleccionStore()
register(STORE)
