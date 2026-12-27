"""Pruebas del módulo `ebay` (tienda de búsqueda)."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from rastro.searches import get_source
from rastro.searches.base import SearchQuery
from rastro.searches.ebay import SOURCE, EbaySearch
from rastro.stores.base import Blocked, ParseError

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "ebay"
_FIXED = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
_QUERY = SearchQuery(text='"tintin"')
_SEARCH = "https://api.ebay.com/buy/browse/v1/item_summary/search?"


def _json_fixture(name: str) -> str:
    """Lee un fixture JSON tal cual (utf-8)."""
    return (_FIXTURES / f"{name}.json").read_text(encoding="utf-8")


def _request(query: SearchQuery, cursor: str | None = None):
    return SOURCE.request_for(query, cursor)


def test_source_identity() -> None:
    assert isinstance(SOURCE, EbaySearch)
    assert SOURCE.id == "ebay"
    assert SOURCE.name == "eBay.es"


def test_registro_importa_la_tienda() -> None:
    assert get_source("ebay") is SOURCE


def test_request_for_comillas_filtros_y_cursor() -> None:
    query = SearchQuery(
        text='"tintin"',
        min_price_cents=500,
        max_price_cents=19950,
        category="12463",
    )
    request = _request(query, cursor="50")
    assert request.url == (
        _SEARCH
        + "q=%22tintin%22&sort=newlyListed&limit=50&offset=50"
        + "&filter=price%3A%5B5.00..199.50%5D%2CpriceCurrency%3AEUR"
        + "&category_ids=12463"
    )
    assert request.auth == "ebay"
    assert request.headers == {}


def test_request_for_sin_filtros_ni_cursor() -> None:
    url = _request(_QUERY).url
    assert url == (
        _SEARCH + "q=%22tintin%22&sort=newlyListed&limit=50&offset=0"
    )


def test_web_url_sin_filtros() -> None:
    assert SOURCE.web_url(_QUERY) == (
        "https://www.ebay.es/sch/i.html?_nkw=%22tintin%22&_sop=10"
    )


def test_web_url_con_filtros() -> None:
    query = SearchQuery(
        text='"tintin"',
        min_price_cents=500,
        max_price_cents=19950,
        category="12463",
    )
    assert SOURCE.web_url(query) == (
        "https://www.ebay.es/sch/i.html?_nkw=%22tintin%22&_sop=10"
        "&_udlo=5.00&_udhi=199.50&_sacat=12463"
    )


def test_request_for_solo_minimo() -> None:
    url = _request(SearchQuery(text="tintin", min_price_cents=500)).url
    assert url == (
        _SEARCH
        + "q=tintin&sort=newlyListed&limit=50&offset=0"
        + "&filter=price%3A%5B5.00..%5D%2CpriceCurrency%3AEUR"
    )


def test_request_for_solo_maximo() -> None:
    url = _request(SearchQuery(text="tintin", max_price_cents=19950)).url
    assert url == (
        _SEARCH
        + "q=tintin&sort=newlyListed&limit=50&offset=0"
        + "&filter=price%3A%5B..199.50%5D%2CpriceCurrency%3AEUR"
    )


def test_parse_listado() -> None:
    page = SOURCE.parse(200, _json_fixture("search"), _request(_QUERY).url, _FIXED)
    assert page.no_results is False
    assert page.next_cursor == "50"
    assert len(page.listings) == 3

    auction = page.listings[0]
    assert auction.listing_id == "123456789012"
    assert auction.title == "Tintín. Vuelo 714 para Sidney (subasta)"
    assert auction.url == "https://www.ebay.es/itm/123456789012"
    assert auction.price_cents == 1500
    assert auction.image_url == "https://i.ebayimg.com/images/g/aaa/s-l225.jpg"
    assert auction.seller == "vendedor-subasta"
    assert auction.is_auction is True
    assert auction.auction_ends_at == datetime(2026, 10, 20, 19, 28, tzinfo=timezone.utc)
    assert auction.listed_at == datetime(2026, 10, 10, 8, 0, tzinfo=timezone.utc)
    assert auction.numeric_id == 123456789012

    fixed = page.listings[1]
    assert fixed.price_cents == 999
    assert fixed.is_auction is False
    assert fixed.auction_ends_at is None
    assert fixed.listed_at == datetime(2026, 10, 11, 9, 30, tzinfo=timezone.utc)
    assert fixed.numeric_id == 223344556677

    with_no_image = page.listings[2]
    assert with_no_image.image_url is None
    assert with_no_image.listed_at is None
    assert with_no_image.seller == "vendedor-tercero"
    assert with_no_image.numeric_id == 323232323232


def test_parse_cursor_avanza_sobre_el_offset() -> None:
    request = _request(_QUERY, cursor="50")
    page = SOURCE.parse(200, _json_fixture("search"), request.url, _FIXED)
    assert page.next_cursor == "100"


def test_parse_sin_next_no_hay_cursor() -> None:
    data = json.loads(_json_fixture("search"))
    del data["next"]
    page = SOURCE.parse(200, json.dumps(data), _request(_QUERY).url, _FIXED)
    assert page.next_cursor is None


def test_parse_vacio_no_results() -> None:
    page = SOURCE.parse(200, _json_fixture("search_empty"), _request(_QUERY).url, _FIXED)
    assert page.no_results is True
    assert page.listings == ()
    assert page.next_cursor is None


def test_parse_sin_item_summaries_no_results() -> None:
    page = SOURCE.parse(200, '{"total": 5}', _request(_QUERY).url, _FIXED)
    assert page.no_results is True


def _summary(**changes: object) -> dict:
    """Resumen de anuncio válido con los campos cambiados."""
    base = json.loads(_json_fixture("search"))["itemSummaries"][1]
    base.update(changes)
    return base


def _search_text(items: list) -> str:
    return json.dumps({"total": len(items), "itemSummaries": items})


def test_parse_anuncios_incompletos_se_saltan() -> None:
    sin_id = _summary()
    del sin_id["legacyItemId"]
    text = _search_text(
        [
            None,
            "texto",
            sin_id,
            _summary(title="   "),
            _summary(itemWebUrl=None),
            _summary(itemWebUrl=""),
            _summary(legacyItemId="999999999999", title="Válido"),
        ]
    )
    page = SOURCE.parse(200, text, _request(_QUERY).url, _FIXED)
    assert [listing.listing_id for listing in page.listings] == ["999999999999"]
    assert page.listings[0].title == "Válido"


def test_parse_anuncios_incompletos_sin_ninguno_valido_es_error() -> None:
    text = _search_text([None, {"title": "Sin id"}, {"legacyItemId": "1"}])
    with pytest.raises(ParseError):
        SOURCE.parse(200, text, _request(_QUERY).url, _FIXED)


def test_parse_precio_en_otra_moneda_es_none() -> None:
    text = _search_text(
        [_summary(price={"value": "9.99", "currency": "USD"})]
    )
    page = SOURCE.parse(200, text, _request(_QUERY).url, _FIXED)
    assert page.listings[0].price_cents is None


def test_parse_puja_en_otra_moneda_es_none() -> None:
    text = _search_text(
        [
            _summary(
                buyingOptions=["AUCTION"],
                currentBidPrice={"value": "15.00", "currency": "USD"},
            )
        ]
    )
    page = SOURCE.parse(200, text, _request(_QUERY).url, _FIXED)
    assert page.listings[0].price_cents is None


@pytest.mark.parametrize("status", [429, 503])
def test_parse_blocked(status: int) -> None:
    with pytest.raises(Blocked):
        SOURCE.parse(status, "{}", _QUERY.text, _FIXED)


@pytest.mark.parametrize("status", [401, 403])
def test_parse_rechazo_de_credenciales(status: int) -> None:
    with pytest.raises(ParseError, match=f"eBay rechazó la petición \\(estado {status}\\)"):
        SOURCE.parse(status, "{}", _QUERY.text, _FIXED)


def test_parse_json_roto_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(200, "{no es json", _QUERY.text, _FIXED)


def test_parse_otro_estado_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(500, "{}", _QUERY.text, _FIXED)
