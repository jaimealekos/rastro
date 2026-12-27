"""Pruebas del módulo `milanuncios` (tienda de búsqueda)."""

import gzip
import json
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import pytest

from rastro.searches import get_source
from rastro.searches.base import SearchQuery
from rastro.searches.milanuncios import SOURCE, MilanunciosSearch
from rastro.stores.base import Blocked, ParseError

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "milanuncios"
_FIXED = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
_URL = "https://www.milanuncios.com/anuncios/?s=moneda&orden=date"


@lru_cache(maxsize=None)
def _fixture(name: str) -> str:
    """Lee un fixture HTML comprimido."""
    with gzip.open(_FIXTURES / f"{name}.html.gz", "rt", encoding="utf-8") as f:
        return f.read()


def _props_html(data: dict) -> str:
    """Página mínima con `window.__INITIAL_PROPS__ = JSON.parse("...")`."""
    inner = json.dumps(data, ensure_ascii=False)
    return (
        "<html><body><script>"
        f"window.__INITIAL_PROPS__ = JSON.parse({json.dumps(inner)})"
        "</script></body></html>"
    )


def test_source_identity() -> None:
    assert isinstance(SOURCE, MilanunciosSearch)
    assert SOURCE.id == "milanuncios"
    assert SOURCE.name == "Milanuncios"


def test_registro_importa_la_tienda() -> None:
    assert get_source("milanuncios") is SOURCE


def test_request_for_comillas_acentos_precio_y_cursor() -> None:
    query = SearchQuery(
        text='"moneda" española', min_price_cents=500, max_price_cents=19950
    )
    assert SOURCE.request_for(query, "2").url == (
        "https://www.milanuncios.com/anuncios/?"
        "s=%22moneda%22+espa%C3%B1ola&orden=date&desde=5&hasta=199.5&pagina=2"
    )


def test_request_for_sin_filtros_ni_cursor() -> None:
    query = SearchQuery(text='"moneda" española')
    assert SOURCE.request_for(query, None).url == (
        "https://www.milanuncios.com/anuncios/?"
        "s=%22moneda%22+espa%C3%B1ola&orden=date"
    )


def test_request_for_precio_entero_exacto() -> None:
    query = SearchQuery(text="moneda", min_price_cents=600)
    url = SOURCE.request_for(query, None).url
    assert url.endswith("&desde=6")
    assert "hasta" not in url


def test_web_url_es_request_for_sin_cursor() -> None:
    query = SearchQuery(
        text='"moneda" española', min_price_cents=500, max_price_cents=19950
    )
    assert SOURCE.web_url(query) == SOURCE.request_for(query, None).url


def test_parse_busqueda_salta_demand_y_trae_primer_anuncio() -> None:
    page = SOURCE.parse(200, _fixture("busqueda"), _URL, _FIXED)
    assert page.no_results is False
    assert page.next_cursor == "2"
    assert len(page.listings) == 39
    assert "320021753" not in {listing.listing_id for listing in page.listings}

    first = page.listings[0]
    assert first.listing_id == "485487353"
    assert first.title == "Amador I Rey de España 1871"
    assert first.url == (
        "https://www.milanuncios.com/monedas-de-coleccion/"
        "amador-i-rey-de-espana-1871-485487353.htm"
    )
    assert first.price_cents == 5900
    assert first.image_url == (
        "https://images.milanuncios.com/api/v1/ma-ad-media-pro/images/"
        "b5d0740e-96d5-4da0-9d31-9acc62a30979?rule=hw545"
    )
    assert first.seller == "228941100"
    assert first.listed_at == datetime(2023, 5, 13, 11, 17, 44, tzinfo=timezone.utc)
    assert first.numeric_id == 485487353
    assert first.is_auction is False
    assert first.auction_ends_at is None


def test_parse_busqueda_p2_ultima_pagina() -> None:
    page = SOURCE.parse(200, _fixture("busqueda_p2"), _URL, _FIXED)
    assert page.no_results is False
    assert page.next_cursor is None
    assert len(page.listings) == 15
    first = page.listings[0]
    assert first.listing_id == "612338435"
    assert first.title == "moneda"
    assert first.price_cents == 8000
    assert first.seller == "231519793"
    assert first.listed_at == datetime(2026, 8, 30, 11, 38, 20, tzinfo=timezone.utc)
    assert first.url == (
        "https://www.milanuncios.com/monedas-de-coleccion/moneda-612338435.htm"
    )


def test_parse_busqueda_vacia() -> None:
    page = SOURCE.parse(200, _fixture("busqueda_vacia"), _URL, _FIXED)
    assert page.listings == ()
    assert page.next_cursor is None
    assert page.no_results is True


def test_parse_solo_demand_no_es_no_results() -> None:
    data = {
        "adListPagination": {
            "adList": {
                "ads": [
                    {
                        "id": "1",
                        "title": "Compro",
                        "url": "/monedas/compro-1.htm",
                        "sellType": "demand",
                    }
                ]
            },
            "pagination": {
                "page": 1,
                "totalPages": 1,
                "totalHits": {"relation": "eq", "value": 1},
            },
        }
    }
    page = SOURCE.parse(200, _props_html(data), _URL, _FIXED)
    assert page.listings == ()
    assert page.next_cursor is None
    assert page.no_results is False


def test_parse_titulo_y_anuncio_invalido() -> None:
    data = {
        "adListPagination": {
            "adList": {
                "ads": [
                    {"id": "", "title": "", "url": ""},
                    {
                        "id": "99",
                        "title": "  Moneda   &amp;  billete \n",
                        "url": "/monedas/moneda-99.htm",
                        "price": {"cashPrice": {"value": 12}},
                        "images": ["images.milanuncios.com/a.jpg"],
                        "userId": 7,
                        "publishDate": "2026-01-02T03:04:05Z",
                    },
                ]
            },
            "pagination": {
                "page": 1,
                "totalPages": 1,
                "totalHits": {"relation": "eq", "value": 2},
            },
        }
    }
    page = SOURCE.parse(200, _props_html(data), _URL, _FIXED)
    assert len(page.listings) == 1
    listing = page.listings[0]
    assert listing.title == "Moneda & billete"
    assert listing.price_cents == 1200
    assert listing.url == "https://www.milanuncios.com/monedas/moneda-99.htm"
    assert listing.image_url == "https://images.milanuncios.com/a.jpg?rule=hw545"


def test_parse_todos_invalidos_es_error() -> None:
    data = {
        "adListPagination": {
            "adList": {"ads": [{"id": "", "title": "", "url": ""}]},
            "pagination": {"page": 1, "totalHits": {"value": 1}},
        }
    }
    with pytest.raises(ParseError, match="Milanuncios"):
        SOURCE.parse(200, _props_html(data), _URL, _FIXED)


def test_parse_imagen_con_query_no_anade_rule() -> None:
    data = {
        "adListPagination": {
            "adList": {
                "ads": [
                    {
                        "id": "99",
                        "title": "Moneda",
                        "url": "/monedas/moneda-99.htm",
                        "images": ["images.milanuncios.com/a.jpg?rule=hw1200"],
                    }
                ]
            },
            "pagination": {
                "page": 1,
                "totalPages": 1,
                "totalHits": {"relation": "eq", "value": 1},
            },
        }
    }
    page = SOURCE.parse(200, _props_html(data), _URL, _FIXED)
    assert page.listings[0].image_url == (
        "https://images.milanuncios.com/a.jpg?rule=hw1200"
    )


def test_parse_200_irreconocible_es_error_con_tienda_y_url() -> None:
    with pytest.raises(ParseError) as excinfo:
        SOURCE.parse(200, "<html><body>nada</body></html>", _URL, _FIXED)
    message = str(excinfo.value)
    assert "Milanuncios" in message
    assert _URL in message


@pytest.mark.parametrize("status", [403, 429, 503])
def test_parse_blocked(status: int) -> None:
    with pytest.raises(Blocked):
        SOURCE.parse(status, "", _URL, _FIXED)


def test_parse_otro_estado_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(500, "", _URL, _FIXED)


@pytest.mark.parametrize(
    ("ads", "total_pages"),
    [
        ([{"sellType": "demand"}, {"id": ""}], 1),
        ([{"sellType": "demand"}], "muchas"),
        ([{"sellType": "demand"}], None),
    ],
)
def test_parse_anuncios_o_paginas_ilegibles_es_error(ads, total_pages) -> None:
    data = {
        "adListPagination": {
            "adList": {"ads": ads},
            "pagination": {
                "page": 1,
                "totalPages": total_pages,
                "totalHits": {"value": 2},
            },
        }
    }
    with pytest.raises(ParseError):
        SOURCE.parse(200, _props_html(data), _URL, _FIXED)


def test_parse_imagen_mal_formada_no_tumba_la_pagina() -> None:
    ad = {
        "id": "99",
        "title": "Moneda",
        "url": "/monedas/moneda-99.htm",
        "images": ["http://[::1"],
    }
    data = {
        "adListPagination": {
            "adList": {"ads": [ad]},
            "pagination": {"page": 1, "totalPages": 1, "totalHits": {"value": 1}},
        }
    }
    page = SOURCE.parse(200, _props_html(data), _URL, _FIXED)
    assert [listing.listing_id for listing in page.listings] == ["99"]
