"""Pruebas del módulo `catawiki` (tienda de búsqueda)."""

import gzip
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from rastro.searches import get_source
from rastro.searches.base import SearchQuery
from rastro.searches.catawiki import SOURCE, CatawikiSearch
from rastro.stores.base import Blocked, ParseError

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "catawiki"
_FIXED = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


def _fixture(name: str) -> str:
    """Lee un fixture real comprimido con gzip."""
    with gzip.open(_FIXTURES / f"{name}.html.gz") as handle:
        return handle.read().decode("utf-8")


def _url(query: SearchQuery, cursor: str | None = None) -> str:
    return SOURCE.request_for(query, cursor).url


def _search_html(search_lots: dict, current_page: int = 1) -> str:
    """HTML mínimo con `__NEXT_DATA__` y `searchLots`."""
    data = {
        "props": {
            "pageProps": {
                "currentPage": current_page,
                "lotsPerPage": 48,
                "searchLots": search_lots,
            }
        }
    }
    raw = json.dumps(data)
    return (
        '<html><body><script id="__NEXT_DATA__" type="application/json">'
        f"{raw}</script></body></html>"
    )


def test_source_identity() -> None:
    assert isinstance(SOURCE, CatawikiSearch)
    assert SOURCE.id == "catawiki"
    assert SOURCE.name == "Catawiki"
    assert SOURCE.newest_first is False


def test_registro_importa_la_tienda() -> None:
    assert get_source("catawiki") is SOURCE


def test_request_for_comillas_acentos_y_cursor() -> None:
    query = SearchQuery(
        text='"acción"', min_price_cents=500, max_price_cents=2000
    )
    url = _url(query, cursor="2")
    parsed = urlparse(url)
    assert parsed.scheme == "https"
    assert parsed.netloc == "www.catawiki.com"
    assert parsed.path == "/es/s"
    assert "q=%22acci%C3%B3n%22" in url
    assert parse_qs(parsed.query) == {"q": ['"acción"'], "page": ["2"]}


def test_request_for_sin_cursor_ni_filtro_precio() -> None:
    url = _url(SearchQuery(text="moneda plata", min_price_cents=500))
    assert url == "https://www.catawiki.com/es/s?q=moneda+plata"
    assert "page=" not in url
    assert "min_price" not in url
    assert "max_price" not in url


def test_web_url_es_la_misma_que_la_peticion() -> None:
    query = SearchQuery(text='"moneda plata"')
    assert SOURCE.web_url(query) == _url(query, None)


def test_parse_busqueda() -> None:
    query = SearchQuery(text="amadeo saboya")
    page = SOURCE.parse(200, _fixture("busqueda"), _url(query), _FIXED)
    assert page.no_results is False
    assert page.next_cursor is None
    assert len(page.listings) == 1
    listing = page.listings[0]
    assert listing.listing_id == "109689735"
    assert listing.numeric_id == 109689735
    assert listing.title == (
        "Italia, Saboya Vittorio Amedeo III (1773-1796). Doppia 1786. "
        "Oro - § MONEDA TASADA §"
    )
    assert listing.url == (
        "https://www.catawiki.com/es/l/"
        "109689735-italia-saboya-vittorio-amedeo-iii-1773-1796-doppia-1786"
    )
    assert listing.image_url == (
        "https://assets.catawiki.com/image/cw_thumb2/plain/assets/catawiki/"
        "assets/2026/12/22/c/a/d/"
        "cad5e8d4-591e-4fb9-941c-5a979626ff61.jpg"
    )
    assert listing.price_cents is None
    assert listing.is_auction is True
    assert listing.auction_ends_at is None
    assert listing.listed_at is None
    assert listing.seller is None


def test_parse_busqueda_p2_cursor_y_precio_directo() -> None:
    query = SearchQuery(text="moneda plata")
    page = SOURCE.parse(
        200, _fixture("busqueda_p2"), _url(query, cursor="2"), _FIXED
    )
    assert page.no_results is False
    assert page.next_cursor == "3"
    assert len(page.listings) == 48
    buy_now = [item for item in page.listings if item.price_cents is not None]
    assert len(buy_now) == 12
    direct = next(item for item in buy_now if item.listing_id == "109573749")
    assert direct.price_cents == 9800
    assert direct.is_auction is False


def test_parse_busqueda_vacia_solo_parecidos() -> None:
    query = SearchQuery(text="zzqxwvbnkjh")
    page = SOURCE.parse(200, _fixture("busqueda_vacia"), _url(query), _FIXED)
    assert page.no_results is False
    assert page.listings == ()
    assert page.next_cursor is None


def test_parse_lots_vacio_es_no_results() -> None:
    html = _search_html({"total": 0, "lots": []})
    page = SOURCE.parse(200, html, _url(SearchQuery(text="x")), _FIXED)
    assert page.no_results is True
    assert page.listings == ()
    assert page.next_cursor is None


def test_parse_solo_parecidos_con_total_mayor_no_da_cursor() -> None:
    lots = [
        {"id": 1, "title": "Parecido", "url": "/es/l/1-x", "isVectorSearchResult": True}
    ]
    html = _search_html({"total": 500, "lots": lots})
    page = SOURCE.parse(200, html, _url(SearchQuery(text="x")), _FIXED)
    assert page.no_results is False
    assert page.listings == ()
    assert page.next_cursor is None


def test_parse_skip_incompletos_y_error_si_ninguno() -> None:
    lots = [
        {"id": 1, "title": "", "url": "/es/l/1-x"},
        {"id": 2, "title": "Sin url"},
    ]
    with pytest.raises(ParseError):
        SOURCE.parse(
            200,
            _search_html({"total": 2, "lots": lots}),
            _url(SearchQuery(text="x")),
            _FIXED,
        )



def test_parse_200_irreconocible_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(200, "<html><body>nada</body></html>", "https://www.catawiki.com/es/s?q=x", _FIXED)


def test_parse_next_data_roto_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(
            200,
            '<script id="__NEXT_DATA__">no json</script>',
            "https://www.catawiki.com/es/s?q=x",
            _FIXED,
        )


def test_parse_sin_search_lots_es_error() -> None:
    html = '<script id="__NEXT_DATA__">{"props":{"pageProps":{}}}</script>'
    with pytest.raises(ParseError):
        SOURCE.parse(200, html, "https://www.catawiki.com/es/s?q=x", _FIXED)


@pytest.mark.parametrize("status", [403, 429, 503])
def test_parse_blocked(status: int) -> None:
    with pytest.raises(Blocked):
        SOURCE.parse(status, "", "https://www.catawiki.com/es/s?q=x", _FIXED)


def test_parse_muro_anti_bots_es_blocked() -> None:
    with pytest.raises(Blocked):
        SOURCE.parse(200, "<html>cf-chl</html>", "https://www.catawiki.com/es/s?q=x", _FIXED)


def test_parse_otro_estado_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(500, "", "https://www.catawiki.com/es/s?q=x", _FIXED)
