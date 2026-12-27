"""Pruebas del módulo `mashops` (tienda de búsqueda)."""

import gzip
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import pytest

from rastro.searches import get_source
from rastro.searches.base import SearchQuery
from rastro.searches.mashops import SOURCE, MashopsSearch
from rastro.stores.base import Blocked, ParseError

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mashops"
_FIXED = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
_URL = "https://www.ma-shops.com/shops/search.php?searchstr=peseta&days_new=14"


@lru_cache(maxsize=None)
def _fixture(name: str) -> str:
    """Lee un fixture HTML comprimido."""
    with gzip.open(_FIXTURES / f"{name}.html.gz", "rt", encoding="utf-8") as f:
        return f.read()


def test_source_identity() -> None:
    assert isinstance(SOURCE, MashopsSearch)
    assert SOURCE.id == "mashops"
    assert SOURCE.name == "MA-Shops"
    assert SOURCE.newest_first is False


def test_registro_importa_la_tienda() -> None:
    assert get_source("mashops") is SOURCE


def test_request_for_comillas_acentos_y_cursor() -> None:
    query = SearchQuery(text='"peseta" española')
    assert SOURCE.request_for(query, "2").url == (
        "https://www.ma-shops.com/shops/search.php?"
        "searchstr=%22peseta%22+espa%C3%B1ola&days_new=14&page=2"
    )
    assert SOURCE.request_for(query, None).url == (
        "https://www.ma-shops.com/shops/search.php?"
        "searchstr=%22peseta%22+espa%C3%B1ola&days_new=14"
    )


def test_request_for_no_incluye_filtro_de_precio() -> None:
    query = SearchQuery(
        text='"peseta" española', min_price_cents=500, max_price_cents=19950
    )
    assert SOURCE.request_for(query, None).url == (
        "https://www.ma-shops.com/shops/search.php?"
        "searchstr=%22peseta%22+espa%C3%B1ola&days_new=14"
    )


def test_web_url_es_request_for_sin_cursor() -> None:
    query = SearchQuery(text='"peseta" española')
    assert SOURCE.web_url(query) == SOURCE.request_for(query, None).url


def test_parse_busqueda_novedades() -> None:
    page = SOURCE.parse(
        200, _fixture("busqueda_novedades"), _URL, _FIXED
    )
    assert page.no_results is False
    assert page.next_cursor is None
    assert len(page.listings) == 33
    first = page.listings[0]
    assert first.listing_id == "2348-134482"
    assert first.title == (
        "1870 ????18-70 SNM Madrid Spain Provisional Government 1870 ????18-70 "
        "SNM 5 Pesetas - Provisional Government Silver (.900) Madrid (5923455) "
        "25g NGC XF 40"
    )
    assert first.url == "https://www.ma-shops.com/coinsnb/item.php?id=134482"
    assert first.price_cents == 8800
    assert first.seller == "Coins NB"
    assert first.image_url == (
        "https://img.ma-shops.com/coinsnb/pic/644x600/grade_4893.jpg"
    )
    assert first.numeric_id is None
    assert first.is_auction is False
    assert first.auction_ends_at is None
    assert first.listed_at is None


def test_parse_busqueda_p1() -> None:
    page = SOURCE.parse(200, _fixture("busqueda_p1"), _URL, _FIXED)
    assert page.no_results is False
    assert page.next_cursor == "2"
    assert len(page.listings) == 100
    first = page.listings[0]
    assert first.listing_id == "2224-10801"
    assert first.title == (
        "Saharawi Republic Saharawi 1000 pesetas 1st Airplane Flight Orvill "
        "Wright PR69 PCGS CuNi coin 1997 Proof"
    )
    assert first.url == "https://www.ma-shops.com/coinsberg/item.php?id=10801"
    assert first.price_cents == 20294
    assert first.image_url == (
        "https://img.ma-shops.com/coinsberg/pic/644x600/"
        "sad60_saharawi_1000_pesetas_1st_airp_3324500931.jpg"
    )
    assert first.seller == "Coinsberg"
    assert first.numeric_id is None


def test_parse_busqueda_vacia_es_pagina_reconocida() -> None:
    page = SOURCE.parse(200, _fixture("busqueda_vacia"), _URL, _FIXED)
    assert page.listings == ()
    assert page.next_cursor is None
    assert page.no_results is False


def test_parse_pagina_reconocida_sin_articulos_validos_es_error() -> None:
    html = (
        '<input name="searchstr" value="x">'
        '<article class="searchResult"></article>'
    )
    with pytest.raises(ParseError, match="MA-Shops"):
        SOURCE.parse(200, html, _URL, _FIXED)


def test_parse_200_irreconocible_es_error_con_tienda_y_url() -> None:
    with pytest.raises(ParseError) as excinfo:
        SOURCE.parse(200, "<html><body>nada</body></html>", _URL, _FIXED)
    message = str(excinfo.value)
    assert "MA-Shops" in message
    assert _URL in message


@pytest.mark.parametrize("status", [403, 429, 503])
def test_parse_blocked(status: int) -> None:
    with pytest.raises(Blocked):
        SOURCE.parse(status, "", _URL, _FIXED)


def test_parse_otro_estado_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(500, "", _URL, _FIXED)
