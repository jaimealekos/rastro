"""Pruebas del módulo `iberlibro` (tienda de búsqueda)."""

import gzip
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from rastro.searches import get_source
from rastro.searches.base import SearchQuery
from rastro.searches.iberlibro import SOURCE, IberlibroSearch
from rastro.stores.base import Blocked, ParseError

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "iberlibro"
_FIXED = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


def _fixture(name: str) -> str:
    """Lee un fixture real comprimido con gzip."""
    with gzip.open(_FIXTURES / f"{name}.html.gz") as handle:
        return handle.read().decode("utf-8")


def _url(query: SearchQuery, cursor: str | None = None) -> str:
    return SOURCE.request_for(query, cursor).url


def test_source_identity() -> None:
    assert isinstance(SOURCE, IberlibroSearch)
    assert SOURCE.id == "iberlibro"
    assert SOURCE.name == "IberLibro"


def test_registro_importa_la_tienda() -> None:
    assert get_source("iberlibro") is SOURCE


def test_request_for_comillas_acentos_precio_y_cursor() -> None:
    query = SearchQuery(
        text='"corazón"', min_price_cents=1000, max_price_cents=6000
    )
    url = _url(query, cursor="30")
    assert url.startswith("https://www.iberlibro.com/servlet/SearchResults?")
    assert "kn=%22coraz%C3%B3n%22" in url
    params = parse_qs(urlparse(url).query)
    assert params == {
        "kn": ['"corazón"'],
        "sortby": ["0"],
        "prl": ["10"],
        "prh": ["60"],
        "bsi": ["30"],
    }
    assert url.index("kn=") < url.index("sortby=")
    assert url.index("sortby=") < url.index("prl=")
    assert url.index("prl=") < url.index("prh=")
    assert url.index("prh=") < url.index("bsi=")


def test_request_for_sin_filtros_ni_cursor() -> None:
    url = _url(SearchQuery(text='"ros de olano"'))
    assert url == (
        "https://www.iberlibro.com/servlet/SearchResults?"
        "kn=%22ros+de+olano%22&sortby=0"
    )
    assert "prl=" not in url
    assert "prh=" not in url
    assert "bsi=" not in url


def test_request_for_precio_decimal() -> None:
    url = _url(SearchQuery(text="libro", min_price_cents=550))
    assert "prl=5.5" in url


def test_web_url_es_la_misma_que_la_peticion() -> None:
    query = SearchQuery(
        text='"ros de olano"', min_price_cents=1000, max_price_cents=6000
    )
    assert SOURCE.web_url(query) == _url(query, None)


def test_parse_busqueda() -> None:
    query = SearchQuery(text='"ros de olano"')
    page = SOURCE.parse(200, _fixture("busqueda"), _url(query), _FIXED)
    assert page.no_results is False
    assert page.next_cursor == "30"
    assert len(page.listings) == 30
    first = page.listings[0]
    assert first.listing_id == "32583182684"
    assert first.numeric_id == 32583182684
    assert first.title == "Episodios nacionales IV Aita Tettauen"
    assert first.price_cents == 2813
    assert first.seller == "Home-set"
    assert first.url == (
        "https://www.iberlibro.com/"
        "Episodios-nacionales-IV-Aita-Tettauen-Benito/32583182684/bd"
    )
    assert first.image_url == (
        "https://pictures.abebooks.com/isbn/9788490073056-es._SL300_.jpg"
    )
    assert first.is_auction is False
    assert first.auction_ends_at is None
    assert first.listed_at is None


def test_parse_busqueda_p2_con_precio_y_cursor() -> None:
    query = SearchQuery(
        text='"ros de olano"', min_price_cents=1000, max_price_cents=6000
    )
    page = SOURCE.parse(
        200, _fixture("busqueda_p2"), _url(query, cursor="30"), _FIXED
    )
    assert page.no_results is False
    assert page.next_cursor == "60"
    assert len(page.listings) == 30
    first = page.listings[0]
    assert first.listing_id == "32477433291"
    assert first.price_cents == 1447
    assert first.seller == "Libros Tobal"


def test_parse_busqueda_vacia() -> None:
    query = SearchQuery(text="zzqxwvbnkjh")
    page = SOURCE.parse(200, _fixture("busqueda_vacia"), _url(query), _FIXED)
    assert page.no_results is True
    assert page.listings == ()
    assert page.next_cursor is None


def _html_with_ld(payload: object) -> str:
    """HTML mínimo con un bloque JSON-LD."""
    raw = json.dumps(payload)
    return f'<html><body><script type="application/ld+json">{raw}</script></body></html>'


def test_parse_precio_no_eur_es_none_y_skipea_incompletos() -> None:
    payload = {
        "@type": "ItemList",
        "itemListElement": [
            {"item": {"name": "Sin id", "url": "https://www.iberlibro.com/x/bd"}},
            {
                "item": {
                    "name": "  Libro   con &amp; entidad ",
                    "url": "https://www.iberlibro.com/libro/123/bd",
                    "image": "/img/123.jpg",
                    "offers": {
                        "sku": "123",
                        "price": 12.5,
                        "priceCurrency": "USD",
                        "seller": {"name": "Vendedor"},
                    },
                }
            },
        ],
    }
    page = SOURCE.parse(
        200,
        _html_with_ld(payload),
        "https://www.iberlibro.com/servlet/SearchResults?kn=x&sortby=0",
        _FIXED,
    )
    assert len(page.listings) == 1
    listing = page.listings[0]
    assert listing.listing_id == "123"
    assert listing.numeric_id == 123
    assert listing.title == "Libro con & entidad"
    assert listing.price_cents is None
    assert listing.image_url == "https://www.iberlibro.com/img/123.jpg"
    assert page.next_cursor is None


def test_parse_todos_incompletos_es_error() -> None:
    payload = {
        "@type": "ItemList",
        "itemListElement": [
            {"item": {"url": "https://www.iberlibro.com/x/bd"}},
            {"item": {"name": "Sin url", "offers": {"sku": "1"}}},
        ],
    }
    with pytest.raises(ParseError):
        SOURCE.parse(200, _html_with_ld(payload), "https://www.iberlibro.com/", _FIXED)


@pytest.mark.parametrize("status", [403, 429, 503])
def test_parse_blocked(status: int) -> None:
    with pytest.raises(Blocked):
        SOURCE.parse(status, "", "https://www.iberlibro.com/", _FIXED)


def test_parse_muro_anti_bots_es_blocked() -> None:
    with pytest.raises(Blocked):
        SOURCE.parse(200, "<html>cf-chl</html>", "https://www.iberlibro.com/", _FIXED)


def test_parse_200_irreconocible_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(200, "<html><body>otra página</body></html>", "https://www.iberlibro.com/", _FIXED)


def test_parse_otro_estado_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(500, "", "https://www.iberlibro.com/", _FIXED)
