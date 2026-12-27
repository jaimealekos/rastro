"""Tipos comunes, errores y utilidades de precio de las tiendas."""

import re
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol
from urllib.parse import urlparse

from rastro.fetchrequest import FetchRequest


@dataclass(frozen=True)
class Snapshot:
    """Estado puntual de un producto en una tienda."""

    title: str                 # nunca vacío
    price_cents: int | None    # None si no hay precio de compra (sin stock / sin oferta destacada)
    available: bool            # True solo si price_cents no es None y la tienda lo da por disponible
    image_url: str | None
    auction_ends_at: datetime | None = None  # fin de la subasta, si es subasta y se conoce
    seller: str | None = None                # vendedor, si la tienda lo da


class StoreError(Exception):
    """Error de una tienda."""


class Blocked(StoreError):
    """Captcha, reto antibots, 403/429/503: transitorio."""

    retry_after: str | None = None


class ProductNotFound(StoreError):
    """404/410: el producto no existe."""


class ParseError(StoreError):
    """200 pero la ficha no se reconoce."""


class UnsupportedUrl(StoreError):
    """El enlace no es de una tienda soportada o no es de producto."""


class Store(Protocol):
    """Interfaz que implementa cada tienda soportada."""

    id: str        # "amazon", "pccomponentes": clave estable guardada en la base
    name: str      # "Amazon.es", "PcComponentes": para el portal

    def matches(self, url: str) -> bool: ...
    def canonical_url(self, url: str) -> str: ...
    def request_for(self, url: str) -> FetchRequest: ...
    def parse(self, status: int, html: str, url: str) -> Snapshot: ...


_EUR_RE = re.compile(r"^\d{1,3}(?:\.\d{3})*(?:,\d+)?$|^\d+(?:,\d+)?$")
_DECIMAL_RE = re.compile(r"^\d+(?:\.\d+)?$")


def _to_cents(value: Decimal) -> int:
    """Convierte euros a céntimos con redondeo ROUND_HALF_UP."""
    return int((value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def parse_eur(text: str) -> int:
    """Convierte un precio en formato europeo («1.234,56 €») a céntimos."""
    cleaned = re.sub(r"\s+", "", text.replace("€", ""))
    if not _EUR_RE.match(cleaned):
        raise ValueError(f"Precio no reconocido: {text!r}")
    return _to_cents(Decimal(cleaned.replace(".", "").replace(",", ".")))


def parse_decimal_price(text: str) -> int:
    """Convierte un precio con punto decimal y sin miles («227.93») a céntimos."""
    cleaned = text.strip()
    if not _DECIMAL_RE.match(cleaned):
        raise ValueError(f"Precio no reconocido: {text!r}")
    return _to_cents(Decimal(cleaned))


def format_eur(cents: int) -> str:
    """Formatea céntimos como precio español («1.234,56\\xa0€»)."""
    sign = "-" if cents < 0 else ""
    whole, fraction = divmod(abs(cents), 100)
    grouped = f"{whole:,}".replace(",", ".")
    return f"{sign}{grouped},{fraction:02d}\xa0€"


_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1


def _clean_text(text: str) -> str:
    """Cambia los caracteres surrogate sueltos por U+FFFD."""
    return _SURROGATE_RE.sub("\ufffd", text)


def _valid_http_url(url: str | None) -> str | None:
    """La url si es http(s) con host; `None` si no o si no se puede analizar."""
    if url is None:
        return None
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not hostname:
        return None
    return url


def clean_snapshot(snapshot: Snapshot) -> Snapshot:
    """Snapshot con textos saneados e imagen solo http(s)."""
    image_url = (
        _valid_http_url(_clean_text(snapshot.image_url))
        if snapshot.image_url is not None
        else None
    )
    return replace(
        snapshot,
        title=_clean_text(snapshot.title),
        image_url=image_url,
        seller=_clean_text(snapshot.seller) if snapshot.seller is not None else None,
    )
