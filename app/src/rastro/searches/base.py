"""Tipos comunes y utilidades puras de la vigilancia de búsquedas."""

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from rastro.fetchrequest import FetchRequest
from rastro.stores.base import (
    _INT64_MAX,
    _INT64_MIN,
    _clean_text,
    _valid_http_url,
)


@dataclass(frozen=True)
class Listing:
    """Un resultado de búsqueda en una tienda."""

    listing_id: str            # id del artículo en la tienda, como texto ("706066545", "8z88xd3m2oz3")
    title: str                 # nunca vacío
    url: str                   # absoluta, la que abre el usuario
    price_cents: int | None
    image_url: str | None
    seller: str | None         # None si la tienda no lo da en el listado (todocoleccion)
    is_auction: bool
    auction_ends_at: datetime | None   # con zona; None si no es subasta o no se sabe
    listed_at: datetime | None         # fecha de publicación si la tienda la da (Wallapop, eBay), con zona
    numeric_id: int | None             # int(listing_id) si la tienda usa ids numéricos crecientes, si no None


@dataclass(frozen=True)
class SearchQuery:
    """Los filtros de una búsqueda guardada por el usuario."""

    text: str                       # tal cual la escribió el usuario, comillas incluidas; nunca vacío tras strip
    min_price_cents: int | None = None
    max_price_cents: int | None = None
    category: str | None = None     # identificador de categoría de la tienda, texto libre


@dataclass(frozen=True)
class SearchPage:
    """Una página de resultados de una tienda."""

    listings: tuple[Listing, ...]   # en el orden de la tienda (más reciente primero)
    next_cursor: str | None         # opaco: lo que hay que pasar a request_for para la página siguiente
    no_results: bool                # True si la tienda dice que no hay resultados (las sugerencias NO cuentan)


class SearchSource(Protocol):
    """Interfaz que implementa cada tienda de búsqueda.

    Una tienda cuyos resultados no salen por fecha declara además `newest_first = False`:
    el vigilante lee entonces todas las páginas permitidas en vez de parar en un id visto.
    """

    id: str      # "todocoleccion", "wallapop", "ebay": mismo id que su tienda de precio
    name: str    # "todocoleccion", "Wallapop", "eBay.es": para el portal

    def request_for(self, query: SearchQuery, cursor: str | None) -> FetchRequest: ...
    def web_url(self, query: SearchQuery) -> str: ...
    def parse(self, status: int, text: str, url: str, fetched_at: datetime) -> SearchPage: ...
    # parse lanza Blocked (reto, 403, 429, 503), ParseError (200 no reconocido) de rastro.stores.base.


def normalize_title(title: str) -> str:
    """Minúsculas, sin diacríticos ni signos, con espacios simples."""
    decomposed = unicodedata.normalize("NFKD", title.lower())
    without_marks = "".join(c for c in decomposed if not unicodedata.combining(c))
    spaced = "".join(c if c.isalnum() else " " for c in without_marks)
    return " ".join(spaced.split())


def parse_excluded_words(raw: str) -> tuple[str, ...]:
    """Separa por comas y espacios, normaliza cada palabra, descarta vacías y repetidas.

    La normalización es la misma que la del título, así que «copia-barata» se
    convierte en («copia», «barata») y casa con un título que la contenga.
    """
    words: list[str] = []
    for token in raw.replace(",", " ").split():
        for word in normalize_title(token).split():
            if word not in words:
                words.append(word)
    return tuple(words)


def title_has_excluded(title: str, excluded: Sequence[str]) -> bool:
    """True si alguna palabra excluida aparece como palabra completa en el título.

    `excluded` debe venir ya normalizado (como lo devuelve `parse_excluded_words`).
    """
    words = set(normalize_title(title).split())
    return any(word in words for word in excluded)


def price_in_range(price_cents: int | None, query: SearchQuery) -> bool:
    """True si el precio es None o cae dentro de los límites de la búsqueda."""
    if price_cents is None:
        return True
    if query.min_price_cents is not None and price_cents < query.min_price_cents:
        return False
    if query.max_price_cents is not None and price_cents > query.max_price_cents:
        return False
    return True


def _clean_listing(listing: Listing) -> Listing | None:
    """Listing saneado; `None` si su url no es http(s) con host."""
    url = _valid_http_url(_clean_text(listing.url))
    if url is None:
        return None
    image_url = (
        _valid_http_url(_clean_text(listing.image_url))
        if listing.image_url is not None
        else None
    )
    numeric_id = listing.numeric_id
    if numeric_id is not None and (
        not isinstance(numeric_id, int)
        or not _INT64_MIN <= numeric_id <= _INT64_MAX
    ):
        numeric_id = None
    return replace(
        listing,
        listing_id=_clean_text(listing.listing_id),
        title=_clean_text(listing.title),
        url=url,
        image_url=image_url,
        seller=_clean_text(listing.seller) if listing.seller is not None else None,
        numeric_id=numeric_id,
    )


def clean_page(page: SearchPage) -> SearchPage:
    """Página con anuncios y textos saneados; quita los de url no http(s)."""
    listings = []
    for listing in page.listings:
        cleaned = _clean_listing(listing)
        if cleaned is not None:
            listings.append(cleaned)
    next_cursor = (
        _clean_text(page.next_cursor) if page.next_cursor is not None else None
    )
    return replace(page, listings=tuple(listings), next_cursor=next_cursor)
