"""Pruebas del módulo `vinted` (tienda de búsqueda)."""

import gzip
import json
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import pytest

from rastro.searches import get_source
from rastro.searches.base import SearchQuery
from rastro.searches.vinted import SOURCE, VintedSearch
from rastro.stores.base import Blocked, ParseError

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "vinted"
_FIXED = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
_URL = "https://www.vinted.es/catalog?search_text=moneda&order=newest_first"


@lru_cache(maxsize=None)
def _fixture(name: str) -> str:
    """Lee un fixture HTML comprimido."""
    with gzip.open(_FIXTURES / f"{name}.html.gz", "rt", encoding="utf-8") as f:
        return f.read()


def _chunk(joined: str) -> str:
    """Página mínima con el vuelo Next.js en un solo `__next_f.push`."""
    return (
        "<html><body><script>self.__next_f.push([1,"
        f"{json.dumps(joined)}])</script></body></html>"
    )


def test_source_identity() -> None:
    assert isinstance(SOURCE, VintedSearch)
    assert SOURCE.id == "vinted"
    assert SOURCE.name == "Vinted"


def test_registro_importa_la_tienda() -> None:
    assert get_source("vinted") is SOURCE


def test_request_for_comillas_acentos_precio_y_cursor() -> None:
    query = SearchQuery(
        text='"moneda" española', min_price_cents=500, max_price_cents=19950
    )
    assert SOURCE.request_for(query, "3").url == (
        "https://www.vinted.es/catalog?"
        "search_text=%22moneda%22+espa%C3%B1ola&order=newest_first"
        "&price_from=5&price_to=199.5&currency=EUR&page=3"
    )


def test_request_for_sin_filtros_ni_cursor() -> None:
    query = SearchQuery(text='"moneda" española')
    assert SOURCE.request_for(query, None).url == (
        "https://www.vinted.es/catalog?"
        "search_text=%22moneda%22+espa%C3%B1ola&order=newest_first"
    )


def test_request_for_solo_minimo_entero_con_eur() -> None:
    query = SearchQuery(text="moneda", min_price_cents=600)
    url = SOURCE.request_for(query, None).url
    assert "price_from=6&currency=EUR" in url
    assert "price_to" not in url


def test_web_url_es_request_for_sin_cursor() -> None:
    query = SearchQuery(
        text='"moneda" española', min_price_cents=500, max_price_cents=19950
    )
    assert SOURCE.web_url(query) == SOURCE.request_for(query, None).url


def test_parse_busqueda_p1() -> None:
    page = SOURCE.parse(200, _fixture("busqueda"), _URL, _FIXED)
    assert page.no_results is False
    assert page.next_cursor == "2"
    assert len(page.listings) == 96
    first = page.listings[0]
    assert first.listing_id == "11296747191"
    assert first.title == "Silver 5-peseta coins Amadeo I Spain"
    assert first.url == (
        "https://www.vinted.es/items/"
        "11296747191-silver-5-peseta-coins-amadeo-i-spain"
    )
    assert first.price_cents == 3699
    assert first.image_url == (
        "https://images1.vinted.net/t/01_01b2a_f6kZeyx39NJvi9Cr6oWD9u53/"
        "310x430/176ae039.webp?s=b532f8fefeb2f6f983e70f333484700037186473"
    )
    assert first.seller == "3212049798"
    assert first.numeric_id == 11296747191
    assert first.is_auction is False
    assert first.auction_ends_at is None
    assert first.listed_at is None


def test_parse_busqueda_p2() -> None:
    page = SOURCE.parse(200, _fixture("busqueda_p2"), _URL, _FIXED)
    assert page.no_results is False
    assert page.next_cursor == "3"
    assert len(page.listings) == 96
    first = page.listings[0]
    assert first.listing_id == "11038043661"
    assert first.title == "2000 pesetas 1996 unesco"
    assert first.url == (
        "https://www.vinted.es/items/11038043661-2000-pesetas-1996-unesco"
    )
    assert first.price_cents == 6499
    assert first.seller == "3219834032"


def test_parse_busqueda_vacia() -> None:
    page = SOURCE.parse(200, _fixture("busqueda_vacia"), _URL, _FIXED)
    assert page.listings == ()
    assert page.next_cursor is None
    assert page.no_results is True


def test_parse_precio_en_otra_moneda_es_none() -> None:
    joined = (
        '"items":{"items":[{"id": 5, "productItem": {'
        '"title": "Moneda", "url": "/items/5-moneda", '
        '"price": {"amount": "10.00", "currencyCode": "USD"}, '
        '"thumbnailUrl": "https://images1.vinted.net/x.jpg", '
        '"user": {"id": 8}}}],'
        '"pagination": {"current_page": 1, "total_pages": 1, "total_entries": 1}}'
    )
    page = SOURCE.parse(200, _chunk(joined), _URL, _FIXED)
    assert page.listings[0].price_cents is None


def test_parse_items_sin_titulo_se_saltan_y_si_todos_mal_es_error() -> None:
    joined = (
        '"items":{"items":[{"id": 5, "productItem": {"title": "", '
        '"url": "/items/5-moneda"}}],'
        '"pagination": {"current_page": 1, "total_pages": 1, "total_entries": 1}}'
    )
    with pytest.raises(ParseError, match="Vinted"):
        SOURCE.parse(200, _chunk(joined), _URL, _FIXED)


def test_parse_200_irreconocible_es_error_con_tienda_y_url() -> None:
    with pytest.raises(ParseError) as excinfo:
        SOURCE.parse(200, "<html><body>nada</body></html>", _URL, _FIXED)
    message = str(excinfo.value)
    assert "Vinted" in message
    assert _URL in message


@pytest.mark.parametrize("status", [403, 429, 503])
def test_parse_blocked(status: int) -> None:
    with pytest.raises(Blocked):
        SOURCE.parse(status, "", _URL, _FIXED)


def test_parse_otro_estado_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(500, "", _URL, _FIXED)
