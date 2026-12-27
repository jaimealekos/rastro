"""Tienda de precio discogs.com por la API oficial de Discogs.

Los JSON de prueba son inventados y mínimos: no hay muestra real de la API.
"""

import json
import re
from urllib.parse import urljoin, urlparse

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
from rastro.stores.jsonld import plain_text

_HOSTS = {"www.discogs.com", "discogs.com"}
# /release/<id>[-slug] o /<idioma>/release/<id>[-slug]
_RELEASE_RE = re.compile(
    r"^/(?:[A-Za-z]{2}(?:_[A-Za-z]{2})?/)?release/(\d+)(?:-[^/]+)?/?$"
)
_API_RELEASE = "https://api.discogs.com/releases"
_IMAGES_BASE = "https://www.discogs.com/"


def _unsupported(url: str) -> UnsupportedUrl:
    """Error común cuando el enlace no es la ficha de un lanzamiento."""
    return UnsupportedUrl(
        f"Ese enlace de Discogs no es la ficha de un lanzamiento: {url}"
    )


def _release_id(url: str) -> str | None:
    """Número del lanzamiento en la ruta, o `None` si no es una ficha."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if (parsed.hostname or "").lower() not in _HOSTS:
        return None
    match = _RELEASE_RE.match(parsed.path)
    return match.group(1) if match is not None else None


def _error_parse(message: str, url: str) -> ParseError:
    """Error de respuesta inesperada, con la tienda y la url."""
    return ParseError(f"{message} de Discogs: {url}")


def _price_cents(data: dict) -> int | None:
    """Céntimos de `lowest_price` en euros; `None` si falta o no se entiende."""
    raw = data.get("lowest_price")
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        text = str(raw)
    elif isinstance(raw, str):
        text = raw.strip()
    else:
        return None
    try:
        cents = parse_decimal_price(text)
    except ValueError:
        return None
    return cents if cents > 0 else None


def _available(data: dict, price_cents: int | None) -> bool:
    """True si hay precio y `num_for_sale` es mayor que cero."""
    num_for_sale = data.get("num_for_sale")
    if isinstance(num_for_sale, bool) or not isinstance(num_for_sale, int):
        return False
    return num_for_sale > 0 and price_cents is not None


def _absolute_image(raw: str) -> str:
    """Convierte la imagen en absoluta si viniera relativa o sin esquema."""
    if raw.startswith("//"):
        return f"https:{raw}"
    if urlparse(raw).scheme.lower() in ("http", "https"):
        return raw
    return urljoin(_IMAGES_BASE, raw)


def _image_url(data: dict) -> str | None:
    """Imagen `uri150`, `uri` o `thumb` de la primera imagen; `None` si no hay."""
    images = data.get("images")
    if not isinstance(images, list) or not images:
        return None
    first = images[0]
    if not isinstance(first, dict):
        return None
    for key in ("uri150", "uri", "thumb"):
        raw = first.get(key)
        if isinstance(raw, str) and raw.strip():
            return _absolute_image(raw.strip())
    return None


class DiscogsStore:
    """Implementación del protocolo `Store` para discogs.com."""

    id = "discogs"
    name = "Discogs"

    def matches(self, url: str) -> bool:
        return _release_id(url) is not None

    def canonical_url(self, url: str) -> str:
        release_id = _release_id(url)
        if release_id is None:
            raise _unsupported(url)
        return f"https://www.discogs.com/release/{release_id}"

    def request_for(self, url: str) -> FetchRequest:
        release_id = _release_id(url)
        if release_id is None:
            raise _unsupported(url)
        return FetchRequest(
            f"{_API_RELEASE}/{release_id}?curr_abbr=EUR", auth="discogs"
        )

    def parse(self, status: int, text: str, url: str) -> Snapshot:
        if status == 401:
            raise ParseError(
                f"Discogs rechazó la petición (HTTP 401): revisa el token en "
                f"Ajustes: {url}"
            )
        if status in (404, 410):
            raise ProductNotFound(
                f"Discogs dice que el lanzamiento no existe (HTTP {status}): {url}"
            )
        if status in (403, 429, 503) or detect_bot_wall(text) is not None:
            raise Blocked("Discogs ha bloqueado la petición")
        if status != 200:
            raise ParseError(f"Discogs respondió HTTP {status}: {url}")

        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            raise _error_parse(
                "No encuentro los datos del lanzamiento en la respuesta", url
            )
        if not isinstance(data, dict):
            raise _error_parse(
                "No encuentro los datos del lanzamiento en la respuesta", url
            )
        if not isinstance(data.get("num_for_sale", ""), (int, type(None))):
            raise _error_parse("No encuentro cuántas copias hay en venta", url)
        title = plain_text(data.get("title"))
        artist = plain_text(data.get("artists_sort"))
        if not title or not artist:
            raise _error_parse(
                "No encuentro el título o los artistas en la respuesta", url
            )
        price_cents = _price_cents(data)
        available = _available(data, price_cents)
        return Snapshot(
            title=f"{artist} – {title}",
            price_cents=price_cents if available else None,
            available=available,
            image_url=_image_url(data),
        )


STORE = DiscogsStore()
register(STORE)
