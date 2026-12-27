"""Tienda Delcampe.net: enlaces de ficha, respuesta HTTP y anuncio."""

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
    parse_eur,
)

_BASE = "https://www.delcampe.net"
_HOSTS = {"delcampe.net", "www.delcampe.net"}
_SPANISH_PATH_RE = re.compile(r"^/es/coleccionismo/.+-\d+\.html/?$")
_ITEM_SUFFIX_RE = re.compile(r"-\d+\.html/?$")
_ITEM_ID_RE = re.compile(r"-(\d+)\.html/?$")
_SELLER_RE = re.compile(r"^\s*(.+?)\s+vende hasta\b", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")


def _unsupported(url: str) -> UnsupportedUrl:
    """Error común cuando el enlace no es la ficha de un artículo."""
    return UnsupportedUrl(
        f"Ese enlace de Delcampe no es la ficha de un artículo: {url}"
    )


def _clean_text(value: object) -> str:
    """Texto con espacios colapsados; vacío si no es texto."""
    if not isinstance(value, str):
        return ""
    return _WHITESPACE_RE.sub(" ", value).strip()


def _meta_content(tree: HTMLParser, selector: str) -> str:
    """`content` de la meta indicada; cadena vacía si no está."""
    node = tree.css_first(selector)
    if node is None:
        return ""
    return (node.attributes.get("content") or "").strip()


def _price_cents(tree: HTMLParser) -> int | None:
    """Céntimos de `[data-price-container]`; `None` si falta o no se entiende."""
    node = tree.css_first("[data-price-container]")
    if node is None:
        return None
    text = node.text().strip() or (node.attributes.get("title") or "")
    try:
        return parse_eur(text)
    except ValueError:
        return None


def _seller_name(tree: HTMLParser) -> str | None:
    """Nombre que precede a « vende hasta » en la meta description."""
    description = _meta_content(tree, 'meta[name="description"]')
    match = _SELLER_RE.match(description)
    if match is None:
        return None
    name = _clean_text(match.group(1))
    return name or None


def _image_url(tree: HTMLParser) -> str | None:
    """Url absoluta de `og:image`; `None` si falta."""
    raw = _meta_content(tree, 'meta[property="og:image"]')
    return urljoin(_BASE, raw) if raw else None


class DelcampeStore:
    """Implementación del protocolo `Store` para Delcampe.net."""

    id = "delcampe"
    name = "Delcampe"

    def matches(self, url: str) -> bool:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        if (parsed.hostname or "").lower() not in _HOSTS:
            return False
        return _SPANISH_PATH_RE.match(parsed.path) is not None

    def canonical_url(self, url: str) -> str:
        if not self.matches(url):
            parsed = urlparse(url)
            is_other_language_item = (
                parsed.scheme.lower() in ("http", "https")
                and (parsed.hostname or "").lower() in _HOSTS
                and _ITEM_SUFFIX_RE.search(parsed.path) is not None
            )
            if is_other_language_item:
                raise UnsupportedUrl(
                    "Ese enlace de Delcampe no está en español; "
                    f"pide el enlace de la ficha en español: {url}"
                )
            raise _unsupported(url)
        path = urlparse(url).path.rstrip("/")
        return f"https://www.delcampe.net{path}"

    def request_for(self, url: str) -> FetchRequest:
        """Sin cabeceras ni credenciales propias: la url tal cual."""
        return FetchRequest(url)

    def parse(self, status: int, html: str, url: str) -> Snapshot:
        if status in (403, 429, 503) or detect_bot_wall(html) is not None:
            raise Blocked("delcampe ha pedido verificación")
        if status in (404, 410):
            raise ProductNotFound(
                f"Delcampe dice que el artículo no existe (HTTP {status}): {url}"
            )
        if status != 200:
            raise ParseError(f"delcampe respondió HTTP {status}")

        match = _ITEM_ID_RE.search(urlparse(url).path)
        if match is None:
            raise ParseError(
                "No encuentro el id del artículo en la url de Delcampe: "
                f"{url}"
            )
        item_id = match.group(1)
        tree = HTMLParser(html)
        title_node = tree.css_first(f"[data-item-title-{item_id}]")
        title = _clean_text(title_node.text()) if title_node is not None else ""
        if not title:
            raise ParseError(
                "No encuentro el título en la ficha de Delcampe; "
                f"puede que hayan cambiado la página: {url}"
            )
        price_cents = _price_cents(tree)
        return Snapshot(
            title=title,
            price_cents=price_cents,
            available=price_cents is not None,
            image_url=_image_url(tree),
            auction_ends_at=None,
            seller=_seller_name(tree),
        )


STORE = DelcampeStore()
register(STORE)
