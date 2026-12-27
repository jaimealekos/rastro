"""Pruebas del módulo `wallapop` (tienda de búsqueda)."""

import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from rastro.searches import get_source, replace
from rastro.searches.base import SearchQuery
from rastro.searches.wallapop import SOURCE, WallapopSearch
from rastro.stores.base import Blocked, ParseError

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "wallapop"
_FIXED = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
_QUERY = SearchQuery(text='"tintin"')


def _json_fixture(name: str) -> str:
    """Lee un fixture JSON tal cual (utf-8)."""
    return (_FIXTURES / f"{name}.json").read_text(encoding="utf-8")


def _request(query: SearchQuery, cursor: str | None = None):
    return SOURCE.request_for(query, cursor)


def test_source_identity() -> None:
    assert isinstance(SOURCE, WallapopSearch)
    assert SOURCE.id == "wallapop"
    assert SOURCE.name == "Wallapop"


def test_registro_importa_la_tienda() -> None:
    assert get_source("wallapop") is SOURCE


def test_instancia_por_defecto_en_el_registro() -> None:
    url = get_source("wallapop").request_for(_QUERY, None).url
    params = parse_qs(urlparse(url).query)
    assert params["latitude"] == ["40.4168"]
    assert params["longitude"] == ["-3.7038"]


def test_replace_sustituye_la_instancia() -> None:
    original = get_source("wallapop")
    try:
        nueva = WallapopSearch(1.5, 2.5)
        replace(nueva)
        assert get_source("wallapop") is nueva
    finally:
        replace(original)


def test_replace_desconocido_es_error() -> None:
    class _Desconocida:
        id = "no-existe"
        name = "No existe"

    with pytest.raises(KeyError, match="Tienda de búsqueda desconocida"):
        replace(_Desconocida())


def test_request_for_comillas_filtros_y_cursor() -> None:
    query = SearchQuery(
        text='"tintin"',
        min_price_cents=500,
        max_price_cents=19950,
        category="12463",
    )
    url = _request(query, cursor="TOKEN").url
    assert url == (
        "https://api.wallapop.com/api/v3/search?"
        "keywords=%22tintin%22&order_by=newest&source=search_box"
        "&latitude=40.4168&longitude=-3.7038"
        "&min_sale_price=5&max_sale_price=199.5&category_id=12463&next_page=TOKEN"
    )


def test_web_url_sin_filtros() -> None:
    assert SOURCE.web_url(_QUERY) == (
        "https://es.wallapop.com/app/search?keywords=%22tintin%22&order_by=newest_first"
    )


def test_web_url_con_filtros() -> None:
    query = SearchQuery(
        text='"tintin"',
        min_price_cents=500,
        max_price_cents=19950,
        category="12463",
    )
    assert SOURCE.web_url(query) == (
        "https://es.wallapop.com/app/search?keywords=%22tintin%22&order_by=newest_first"
        "&min_sale_price=5&max_sale_price=199.5&category_id=12463"
    )


def test_request_for_entero_exacto_sin_decimales() -> None:
    url = _request(SearchQuery(text="tintin", min_price_cents=600)).url
    assert "min_sale_price=6&" in url or url.endswith("min_sale_price=6")


def test_request_for_sin_filtros_ni_cursor() -> None:
    url = _request(_QUERY).url
    assert url == (
        "https://api.wallapop.com/api/v3/search?"
        "keywords=%22tintin%22&order_by=newest&source=search_box"
        "&latitude=40.4168&longitude=-3.7038"
    )
    assert "min_sale_price" not in url
    assert "max_sale_price" not in url
    assert "category_id" not in url
    assert "next_page" not in url


def test_request_for_cabeceras_exactas() -> None:
    request = _request(_QUERY)
    assert dict(request.headers) == {
        "Accept": "application/json, text/plain, */*",
        "X-DeviceOS": "0",
        "Origin": "https://es.wallapop.com",
        "Referer": "https://es.wallapop.com/",
    }
    assert request.auth is None


def test_parse_listado_newest() -> None:
    text = _json_fixture("search_newest")
    page = SOURCE.parse(200, text, _request(_QUERY).url, _FIXED)
    assert page.no_results is False
    assert len(page.listings) == 40
    token = json.loads(text)["meta"]["next_page"]
    assert page.next_cursor == token

    first = page.listings[0]
    assert first.listing_id == "8z88xd3m2oz3"
    assert first.title == "Tintín. Vuelo 714 para Sidney."
    assert first.price_cents == 600
    assert first.url == (
        "https://es.wallapop.com/item/tintin-vuelo-714-para-sidney-1312089646"
    )
    assert first.seller == "qzm4yw48e1zv"
    assert first.image_url == (
        "https://cdn.wallapop.com/images/10420/lp/6m/__/"
        "c10420p1312089646/i6791506412.jpg?pictureSize=W640"
    )
    assert first.listed_at == datetime(
        2026, 10, 11, 21, 56, 51, 586000, tzinfo=timezone.utc
    )
    assert first.is_auction is False
    assert first.auction_ends_at is None
    assert first.numeric_id is None


def test_parse_item_reservado_se_devuelve_igual() -> None:
    text = _json_fixture("search_newest")
    data = json.loads(text)
    data["data"]["section"]["payload"]["items"][0]["reserved"]["flag"] = True
    page = SOURCE.parse(200, json.dumps(data), _request(_QUERY).url, _FIXED)
    assert page.listings[0].listing_id == "8z88xd3m2oz3"


def test_parse_lista_vacia_no_results() -> None:
    text = '{"data":{"section":{"payload":{"items":[]}}},"meta":{}}'
    page = SOURCE.parse(200, text, _request(_QUERY).url, _FIXED)
    assert page.no_results is True
    assert page.listings == ()
    assert page.next_cursor is None


def test_parse_dia_sin_anuncios_no_es_no_results() -> None:
    text = '{"data":{"section":{"payload":{"items":[]}}},"meta":{"next_page":"abc"}}'
    page = SOURCE.parse(200, text, _request(_QUERY).url, _FIXED)
    assert page.no_results is False
    assert page.listings == ()
    assert page.next_cursor == "abc"


def _item(**changes: object) -> dict:
    """Item válido de la API de búsqueda con los campos cambiados."""
    item: dict = {
        "id": "8z88xd3m2oz3",
        "title": "Tintín. Vuelo 714 para Sidney.",
        "web_slug": "tintin-vuelo-714-para-sidney-1312089646",
        "price": {"amount": 6.0, "currency": "EUR"},
        "images": [],
        "user_id": "qzm4yw48e1zv",
        "created_at": 1760220000000,
    }
    item.update(changes)
    return item


def _items_text(items: list) -> str:
    return json.dumps({"data": {"section": {"payload": {"items": items}}}, "meta": {}})


def test_parse_items_incompletos_se_saltan() -> None:
    sin_id = _item()
    del sin_id["id"]
    text = _items_text(
        [
            None,
            "texto",
            sin_id,
            _item(title=None),
            _item(title="   "),
            _item(web_slug=""),
            _item(id="8z88xd3m2oz4", title="Válido"),
        ]
    )
    page = SOURCE.parse(200, text, _request(_QUERY).url, _FIXED)
    assert [listing.listing_id for listing in page.listings] == ["8z88xd3m2oz4"]
    assert page.listings[0].title == "Válido"


def test_parse_items_incompletos_sin_ninguno_valido_es_error() -> None:
    text = _items_text([None, {"id": "1"}, {"title": "Sin id"}])
    with pytest.raises(ParseError):
        SOURCE.parse(200, text, _request(_QUERY).url, _FIXED)


def test_parse_precio_en_otra_moneda_es_none() -> None:
    text = _items_text([_item(price={"amount": 6.0, "currency": "USD"})])
    page = SOURCE.parse(200, text, _request(_QUERY).url, _FIXED)
    assert page.listings[0].price_cents is None


def test_parse_precio_sin_moneda_se_lee() -> None:
    text = _items_text([_item(price={"amount": 6.0})])
    page = SOURCE.parse(200, text, _request(_QUERY).url, _FIXED)
    assert page.listings[0].price_cents == 600


@pytest.mark.parametrize("status", [403, 429, 503])
def test_parse_blocked(status: int) -> None:
    with pytest.raises(Blocked):
        SOURCE.parse(status, "{}", _QUERY.text, _FIXED)


def test_parse_json_roto_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(200, "{no es json", _QUERY.text, _FIXED)


def test_parse_sin_items_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(200, '{"data":{"section":{"payload":{}}}}', _QUERY.text, _FIXED)


def test_parse_otro_estado_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(500, "{}", _QUERY.text, _FIXED)
