"""Tienda Milanuncios: enlaces, petición HTTP y ficha de anuncio."""

import html as html_lib
import json
import re
from urllib.parse import urljoin, urlparse, urlunparse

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

_HOSTS = {"milanuncios.com", "www.milanuncios.com"}
_BASE = "https://www.milanuncios.com/"
_MARKER = "window.__INITIAL_PROPS__"
_PARSE_CALL = "JSON.parse("
_DETAIL_RE = re.compile(r"^(.+)-(\d+)\.htm$")


def _unsupported(url: str) -> UnsupportedUrl:
    """Error común cuando el enlace no es la ficha de un anuncio."""
    return UnsupportedUrl(
        f"Ese enlace de Milanuncios no es la ficha de un anuncio: {url}"
    )


def _initial_props(text: str) -> dict:
    """Objeto JSON de `window.__INITIAL_PROPS__ = JSON.parse("...")`."""
    marker = text.find(_MARKER)
    if marker < 0:
        raise ValueError("falta window.__INITIAL_PROPS__")
    equals = text.find("=", marker)
    if equals < 0:
        raise ValueError("falta la asignación de __INITIAL_PROPS__")
    call = text.find(_PARSE_CALL, equals)
    if call < 0:
        raise ValueError("falta JSON.parse de __INITIAL_PROPS__")
    start = call + len(_PARSE_CALL)
    while start < len(text) and text[start].isspace():
        start += 1
    raw, _ = json.JSONDecoder().raw_decode(text, start)
    if not isinstance(raw, str):
        raise ValueError("__INITIAL_PROPS__ no es una cadena JSON")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("__INITIAL_PROPS__ no es un objeto")
    return data


def _clean_title(raw: object) -> str:
    """Título con entidades resueltas y espacios colapsados."""
    if not isinstance(raw, str):
        return ""
    return " ".join(html_lib.unescape(raw).split())


def _price_cents(price: object) -> int | None:
    """Céntimos de `price.cashPrice.value` en euros; `None` si no vale."""
    if not isinstance(price, dict):
        return None
    cash = price.get("cashPrice")
    if not isinstance(cash, dict):
        return None
    value = cash.get("value")
    if value is None or isinstance(value, bool):
        return None
    try:
        return parse_decimal_price(str(value))
    except (ValueError, TypeError):
        return None


def _with_image_rule(url: str) -> str:
    """Añade `rule=hw545` a las imágenes de Milanuncios que llegan sin query."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return url
    if parsed.hostname != "images.milanuncios.com" or parsed.query:
        return url
    return urlunparse(parsed._replace(query="rule=hw545"))


def _absolute_image(raw: object) -> str | None:
    """Imagen absoluta; la tienda puede darla sin esquema."""
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not raw:
        return None
    if raw.startswith("//"):
        url = f"https:{raw}"
    elif raw.startswith(("http://", "https://")):
        url = raw
    elif raw.startswith("/"):
        url = urljoin(_BASE, raw)
    else:
        url = f"https://{raw}"
    return _with_image_rule(url)


def _first_image(images: object) -> str | None:
    if not isinstance(images, list) or not images:
        return None
    return _absolute_image(images[0])


class MilanunciosStore:
    """Implementación del protocolo `Store` para milanuncios.com."""

    id = "milanuncios"
    name = "Milanuncios"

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
        if len(segments) != 2 or not segments[0]:
            raise _unsupported(url)
        category, filename = segments
        if _DETAIL_RE.match(filename) is None:
            raise _unsupported(url)
        return f"https://www.milanuncios.com/{category}/{filename}"

    def request_for(self, url: str) -> FetchRequest:
        """Sin cabeceras ni credenciales propias: la url tal cual."""
        return FetchRequest(url)

    def parse(self, status: int, html: str, url: str) -> Snapshot:
        if status in (403, 429, 503) or detect_bot_wall(html) is not None:
            raise Blocked(f"Milanuncios ha pedido verificación: {url}")
        if status in (404, 410):
            raise ProductNotFound(
                f"Milanuncios dice que el anuncio no existe (HTTP {status}): {url}"
            )
        if status != 200:
            raise ParseError(f"Milanuncios respondió HTTP {status}: {url}")

        try:
            data = _initial_props(html)
        except (ValueError, TypeError):
            raise ParseError(
                f"Milanuncios: no reconozco la ficha del anuncio: {url}"
            ) from None
        ad = data.get("ad")
        if not isinstance(ad, dict):
            raise ParseError(
                f"Milanuncios: no reconozco la ficha del anuncio: {url}"
            )

        title = _clean_title(ad.get("title"))
        if not title:
            raise ParseError(
                f"Milanuncios: no encuentro el título en la ficha: {url}"
            )

        price_cents = _price_cents(ad.get("price"))
        available = price_cents is not None

        author = ad.get("author")
        seller = None
        if isinstance(author, dict):
            author_id = author.get("id")
            if author_id is not None and not isinstance(author_id, bool):
                seller = str(author_id).strip() or None

        return Snapshot(
            title=title,
            price_cents=price_cents if available else None,
            available=available,
            image_url=_first_image(ad.get("images")),
            seller=seller,
        )


STORE = MilanunciosStore()
register(STORE)
