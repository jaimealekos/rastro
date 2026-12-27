"""Pruebas del módulo `ebay` (tienda de precio)."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from rastro.stores import all_stores, find_store
from rastro.stores.base import (
    Blocked,
    ParseError,
    ProductNotFound,
    UnsupportedUrl,
)
from rastro.stores.ebay import STORE, EbayStore

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "ebay"
_URL = "https://www.ebay.es/itm/123456789012"
_GET_ITEM = (
    "https://api.ebay.com/buy/browse/v1/item/get_item_by_legacy_id"
    "?legacy_item_id=123456789012"
)


def _item() -> dict:
    """Objeto del fixture `item.json`."""
    return json.loads((_FIXTURES / "item.json").read_text(encoding="utf-8"))


def _with(**changes) -> str:
    """JSON del item con campos cambiados."""
    data = _item()
    data.update(changes)
    return json.dumps(data)


def test_store_identity() -> None:
    assert isinstance(STORE, EbayStore)
    assert STORE.id == "ebay"
    assert STORE.name == "eBay.es"


def test_importing_package_registers_store() -> None:
    assert "ebay" in [store.id for store in all_stores()]
    assert find_store(_URL).id == "ebay"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.ebay.es/itm/123456789012",
        "https://ebay.es/itm/123456789012",
        "https://www.ebay.es/itm/tintin-vuelo-714/123456789012",
        "https://www.ebay.es/itm/123456789012/",
        "https://www.ebay.es/itm/123456789012?hash=x#top",
    ],
)
def test_matches_true(url: str) -> None:
    assert STORE.matches(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.ebay.es/",
        "https://www.ebay.es/itm/",
        "https://www.ebay.es/itm/tintin-vuelo-714",
        "https://www.ebay.com/itm/123456789012",
        "https://www.amazon.es/dp/B0D8LHH8CX",
    ],
)
def test_matches_false(url: str) -> None:
    assert not STORE.matches(url)


def test_canonical_url_normalizes() -> None:
    assert (
        STORE.canonical_url("https://ebay.es/itm/tintin-vuelo-714/123456789012?x=1#y")
        == "https://www.ebay.es/itm/123456789012"
    )


def test_canonical_url_conserva_var() -> None:
    assert (
        STORE.canonical_url(
            "https://www.ebay.es/itm/tintin/123456789012?var=123456"
        )
        == "https://www.ebay.es/itm/123456789012?var=123456"
    )
    assert (
        STORE.canonical_url("https://www.ebay.es/itm/123456789012?var=abc")
        == "https://www.ebay.es/itm/123456789012"
    )
    assert (
        STORE.canonical_url("https://www.ebay.es/itm/123456789012?var=0")
        == "https://www.ebay.es/itm/123456789012"
    )


def test_canonical_url_unsupported() -> None:
    with pytest.raises(UnsupportedUrl):
        STORE.canonical_url("https://www.ebay.es/itm/tintin-vuelo-714")


def test_request_for_usa_la_api_con_el_id() -> None:
    request = STORE.request_for(_URL)
    assert request.url == _GET_ITEM
    assert request.headers == {}
    assert request.auth == "ebay"


def test_request_for_extrae_digitos_con_slug() -> None:
    request = STORE.request_for("https://www.ebay.es/itm/tintin-vuelo-714/123456789012")
    assert request.url == _GET_ITEM


def test_request_for_envia_legacy_variation_id() -> None:
    request = STORE.request_for("https://www.ebay.es/itm/123456789012?var=654321")
    assert request.url == _GET_ITEM + "&legacy_variation_id=654321"


def test_request_for_unsupported() -> None:
    with pytest.raises(UnsupportedUrl):
        STORE.request_for("https://www.ebay.es/itm/sin-numero")


def test_parse_ficha() -> None:
    snapshot = STORE.parse(200, _with(), _URL)
    assert snapshot.title == "Tintín. Vuelo 714 para Sidney"
    assert snapshot.price_cents == 1250
    assert snapshot.available is True
    assert snapshot.image_url == "https://i.ebayimg.com/images/g/aaa/s-l500.jpg"
    assert snapshot.seller == "vendedor-fijo"
    assert snapshot.auction_ends_at is None


def test_parse_subasta_activa() -> None:
    text = _with(
        buyingOptions=["AUCTION"],
        currentBidPrice={"value": "15.00", "currency": "EUR"},
        itemEndDate="2999-01-01T00:00:00.000Z",
    )
    snapshot = STORE.parse(200, text, _URL)
    assert snapshot.price_cents == 1500
    assert snapshot.available is True
    assert snapshot.auction_ends_at == datetime(2999, 1, 1, tzinfo=timezone.utc)


def test_parse_subasta_terminada_no_disponible() -> None:
    text = _with(
        buyingOptions=["AUCTION"],
        currentBidPrice={"value": "15.00", "currency": "EUR"},
        itemEndDate="2020-01-01T00:00:00.000Z",
    )
    snapshot = STORE.parse(200, text, _URL)
    assert snapshot.available is False
    assert snapshot.price_cents is None


def test_parse_precio_en_otra_moneda_es_error() -> None:
    text = _with(price={"value": "12.50", "currency": "USD"})
    with pytest.raises(ParseError) as error:
        STORE.parse(200, text, _URL)
    mensaje = str(error.value)
    assert "USD" in mensaje
    assert "Rastro solo trabaja en euros" in mensaje


def test_parse_puja_en_otra_moneda_es_error() -> None:
    text = _with(
        buyingOptions=["AUCTION"],
        currentBidPrice={"value": "15.00", "currency": "GBP"},
        itemEndDate="2999-01-01T00:00:00.000Z",
    )
    with pytest.raises(ParseError, match="GBP"):
        STORE.parse(200, text, _URL)


def test_parse_sin_stock_no_disponible() -> None:
    text = _with(
        estimatedAvailabilities=[
            {"estimatedAvailabilityStatus": "OUT_OF_STOCK"}
        ]
    )
    snapshot = STORE.parse(200, text, _URL)
    assert snapshot.available is False
    assert snapshot.price_cents is None


def test_parse_venta_directa_sin_precio_no_disponible() -> None:
    data = _item()
    del data["price"]
    snapshot = STORE.parse(200, json.dumps(data), _URL)
    assert snapshot.available is False
    assert snapshot.price_cents is None


@pytest.mark.parametrize("status", [404, 410])
def test_parse_not_found(status: int) -> None:
    with pytest.raises(ProductNotFound):
        STORE.parse(status, "{}", _URL)


@pytest.mark.parametrize("status", [429, 503])
def test_parse_blocked_status(status: int) -> None:
    with pytest.raises(Blocked):
        STORE.parse(status, "{}", _URL)


@pytest.mark.parametrize("status", [401, 403])
def test_parse_rechazo_de_credenciales_es_error(status: int) -> None:
    with pytest.raises(ParseError, match="eBay rechazó la petición"):
        STORE.parse(status, "{}", _URL)


@pytest.mark.parametrize("status", [400, 500])
def test_parse_otro_estado_es_error(status: int) -> None:
    with pytest.raises(ParseError, match="eBay respondió HTTP"):
        STORE.parse(status, "{}", _URL)


def test_parse_json_roto_es_error() -> None:
    with pytest.raises(ParseError):
        STORE.parse(200, "{no es json", _URL)


def test_parse_sin_titulo_es_error() -> None:
    data = _item()
    data["title"] = "   "
    with pytest.raises(ParseError):
        STORE.parse(200, json.dumps(data), _URL)
