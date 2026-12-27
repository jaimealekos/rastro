"""Pruebas del módulo `delcampe` (tienda de búsqueda)."""

import gzip
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from rastro.searches import get_source
from rastro.searches.base import SearchQuery
from rastro.searches.delcampe import SOURCE, DelcampeSearch
from rastro.stores.base import Blocked, ParseError

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "delcampe"
_FIXED = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


def _fixture(name: str) -> str:
    """Lee un fixture real comprimido con gzip."""
    with gzip.open(_FIXTURES / f"{name}.html.gz") as handle:
        return handle.read().decode("utf-8")


def _url(query: SearchQuery, cursor: str | None = None) -> str:
    return SOURCE.request_for(query, cursor).url


def test_source_identity() -> None:
    assert isinstance(SOURCE, DelcampeSearch)
    assert SOURCE.id == "delcampe"
    assert SOURCE.name == "Delcampe"


def test_registro_importa_la_tienda() -> None:
    assert get_source("delcampe") is SOURCE


def test_request_for_texto_entre_comillas_acentos_precio_y_cursor() -> None:
    query = SearchQuery(
        text='"corazón"', min_price_cents=500, max_price_cents=5000
    )
    url = _url(query, cursor="2")
    assert url.startswith("https://www.delcampe.net/es/coleccionismo/search?")
    assert "term=coraz%C3%B3n" in url
    assert "%22" not in url
    parsed = urlparse(url)
    assert parse_qs(parsed.query) == {
        "term": ["corazón"],
        "order": ["sale_start_datetime"],
        "size": ["60"],
        "search_mode": ["phrase"],
        "page": ["2"],
        "min_price": ["5"],
        "max_price": ["50"],
        "currency": ["EUR"],
    }


def test_request_for_sin_comillas_ni_filtros() -> None:
    url = _url(SearchQuery(text="amadeo saboya"))
    assert url == (
        "https://www.delcampe.net/es/coleccionismo/search?"
        "term=amadeo+saboya&order=sale_start_datetime&size=60"
    )
    assert "search_mode" not in url
    assert "min_price" not in url
    assert "max_price" not in url
    assert "currency" not in url
    assert "page=" not in url


def test_request_for_solo_minimo_lleva_eur() -> None:
    url = _url(SearchQuery(text="moneda", min_price_cents=550))
    parsed = urlparse(url)
    assert parse_qs(parsed.query)["min_price"] == ["5.5"]
    assert parse_qs(parsed.query)["currency"] == ["EUR"]
    assert "max_price" not in parsed.query


def test_web_url_es_la_misma_que_la_peticion() -> None:
    query = SearchQuery(text='"amadeo saboya"', max_price_cents=5000)
    assert SOURCE.web_url(query) == _url(query, None)


def test_parse_busqueda() -> None:
    query = SearchQuery(text='"amadeo saboya"')
    page = SOURCE.parse(200, _fixture("busqueda"), _url(query), _FIXED)
    assert page.no_results is False
    assert page.next_cursor is None
    assert len(page.listings) == 21
    first = page.listings[0]
    assert first.listing_id == "2697869858"
    assert first.numeric_id == 2697869858
    assert first.title == (
        "**ESPAÑA / ESPAGNE - 5 Pesetas 1871 (18 74) DE-M - Amadeo I "
        "Saboya - Plata / Argent 24,93g"
    )
    assert first.url == (
        "https://www.delcampe.net/es/coleccionismo/monedas-billetes/"
        "monedas-espana-1-1931-reino/colecciones/"
        "espana-espagne-5-pesetas-1871-18-74-de-m-amadeo-i-saboya-plata-"
        "argent-24-93g-2697869858.html"
    )
    assert first.price_cents == 5400
    assert first.image_url == (
        "https://www.delcampe.net/static/img_thumb/auction/002/697/869/858_001.jpg?v=1"
    )
    assert first.seller is None
    assert first.is_auction is False
    assert first.auction_ends_at is None
    assert first.listed_at is None
    assert sum(1 for item in page.listings if item.is_auction) == 6


def test_parse_busqueda_p2_cursor() -> None:
    query = SearchQuery(text="peseta", min_price_cents=500, max_price_cents=5000)
    page = SOURCE.parse(
        200, _fixture("busqueda_p2"), _url(query, cursor="2"), _FIXED
    )
    assert page.no_results is False
    assert page.next_cursor == "3"
    assert len(page.listings) == 60
    first = page.listings[0]
    assert first.listing_id == "2682263744"
    assert first.price_cents == 1300
    assert sum(1 for item in page.listings if item.is_auction) == 3


def test_parse_busqueda_vacia() -> None:
    query = SearchQuery(text="zzqxwvbnkjh")
    page = SOURCE.parse(200, _fixture("busqueda_vacia"), _url(query), _FIXED)
    assert page.no_results is True
    assert page.listings == ()
    assert page.next_cursor is None


def test_parse_saltea_incompletos_y_colapsa_titulo() -> None:
    html = (
        '<div class="item-listing"><div id="item-"></div></div>'
        '<div class="item-listing"><div id="item-7">'
        '<a class="item-link" href="/es/coleccionismo/x-7.html" '
        'title="  Moneda &amp;   billete  "></a>'
        '<span class="item-price"> 12,50&nbsp;€ </span>'
        '<img data-lazy="/img/7.jpg">'
        '<div class="selling-type" title="Puja"></div>'
        "</div></div>"
    )
    page = SOURCE.parse(200, html, "https://www.delcampe.net/es/coleccionismo/search?term=x", _FIXED)
    assert len(page.listings) == 1
    item = page.listings[0]
    assert item.listing_id == "7"
    assert item.numeric_id == 7
    assert item.title == "Moneda & billete"
    assert item.price_cents == 1250
    assert item.image_url == "https://www.delcampe.net/img/7.jpg"
    assert item.url == "https://www.delcampe.net/es/coleccionismo/x-7.html"
    assert item.is_auction is True


def test_parse_precio_ilegible_es_none() -> None:
    html = (
        '<div class="item-listing"><div id="item-7">'
        '<a class="item-link" href="/es/coleccionismo/x-7.html" title="Moneda"></a>'
        '<span class="item-price">consultar</span>'
        "</div></div>"
    )
    page = SOURCE.parse(200, html, "https://www.delcampe.net/es/coleccionismo/search?term=x", _FIXED)
    assert page.listings[0].price_cents is None


def test_parse_todos_incompletos_es_error() -> None:
    html = '<div class="item-listing"><div id="item-"></div></div>'
    with pytest.raises(ParseError):
        SOURCE.parse(200, html, "https://www.delcampe.net/es/coleccionismo/search?term=x", _FIXED)


@pytest.mark.parametrize("status", [403, 429, 503])
def test_parse_blocked(status: int) -> None:
    with pytest.raises(Blocked):
        SOURCE.parse(status, "", "https://www.delcampe.net/es/coleccionismo/search?term=x", _FIXED)


def test_parse_muro_anti_bots_es_blocked() -> None:
    with pytest.raises(Blocked):
        SOURCE.parse(200, "<html>cf-chl</html>", "https://www.delcampe.net/es/coleccionismo/search?term=x", _FIXED)


def test_parse_200_irreconocible_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(200, "<html><body>otra página</body></html>", "https://www.delcampe.net/es/coleccionismo/search?term=x", _FIXED)


def test_parse_otro_estado_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(500, "", "https://www.delcampe.net/es/coleccionismo/search?term=x", _FIXED)
