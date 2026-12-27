"""Pruebas del módulo `backmarket`."""

import gzip
import json
from pathlib import Path

import pytest

from rastro.stores import get_store
from rastro.stores.backmarket import STORE, BackMarketStore
from rastro.stores.base import Blocked, ParseError, ProductNotFound, UnsupportedUrl

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_UUID = "ef5660d2-6883-4b81-b47d-86e5720687ef"
_URL = (
    f"https://www.backmarket.es/es-es/p/iphone-13-128-gb-libre/{_UUID}?l=12"
)
_TITLE = "iPhone 13 128GB - Medianoche - Libre"
_IMAGE = (
    "https://d2e6ccujb3mkqf.cloudfront.net/"
    "ef5660d2-6883-4b81-b47d-86e5720687ef-1_72ddd233-c9b6-4f10-a739-447c440b6357.jpg"
)


def _fixture() -> str:
    path = _FIXTURES / "backmarket" / "ficha.html.gz"
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return handle.read()


def _html(product: dict | None) -> str:
    if product is None:
        return "<html><body>vacío</body></html>"
    return (
        "<html><head>"
        f'<script type="application/ld+json">{json.dumps(product)}</script>'
        "</head><body></body></html>"
    )


def _product(**extra) -> dict:
    product = {
        "@type": "Product",
        "name": "Móvil de prueba",
        "image": "https://img.ejemplo.es/m.jpg",
        "offers": {
            "@type": "Offer",
            "price": "286.00",
            "priceCurrency": "EUR",
            "availability": "http://schema.org/InStock",
        },
    }
    product.update(extra)
    return product


def test_identidad_y_registro() -> None:
    assert isinstance(STORE, BackMarketStore)
    assert STORE.id == "backmarket"
    assert STORE.name == "Back Market"
    assert get_store("backmarket") is STORE


@pytest.mark.parametrize(
    "url",
    [
        f"https://www.backmarket.es/es-es/p/iphone-13/{_UUID}",
        f"https://backmarket.es/es-es/p/iphone-13/{_UUID}",
        f"http://WWW.BACKMARKET.ES/es-es/p/iphone-13/{_UUID}",
    ],
)
def test_matches_true(url: str) -> None:
    assert STORE.matches(url)


@pytest.mark.parametrize(
    "url",
    [
        f"https://www.amazon.es/es-es/p/iphone-13/{_UUID}",
        f"https://www.backmarket.pt/es-es/p/iphone-13/{_UUID}",
        f"ftp://www.backmarket.es/es-es/p/iphone-13/{_UUID}",
    ],
)
def test_matches_false(url: str) -> None:
    assert not STORE.matches(url)


def test_canonical_url_conserva_solo_l() -> None:
    raw = (
        f"http://backmarket.es/es-es/p/iphone-13/{_UUID}"
        "?utm_source=x&l=12&ref=y#opiniones"
    )
    assert STORE.canonical_url(raw) == (
        f"https://www.backmarket.es/es-es/p/iphone-13/{_UUID}?l=12"
    )


def test_canonical_url_sin_l_borra_query() -> None:
    raw = f"https://www.backmarket.es/es-es/p/iphone-13/{_UUID}?utm_source=x"
    assert STORE.canonical_url(raw) == (
        f"https://www.backmarket.es/es-es/p/iphone-13/{_UUID}"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://www.backmarket.es/",
        f"https://www.backmarket.es/es-es/p/iphone-13/{_UUID}/extra",
        "https://www.backmarket.es/es-es/p/iphone-13/no-es-uuid?l=12",
        "https://www.backmarket.es/es-es/p/sin-uuid",
        f"https://www.amazon.es/es-es/p/iphone-13/{_UUID}",
    ],
)
def test_canonical_url_no_soportada(url: str) -> None:
    with pytest.raises(UnsupportedUrl):
        STORE.canonical_url(url)


def test_request_for() -> None:
    request = STORE.request_for(_URL)
    assert request.url == _URL
    assert request.auth is None
    assert dict(request.headers) == {}


def test_parse_ficha() -> None:
    snapshot = STORE.parse(200, _fixture(), _URL)
    assert snapshot.title == _TITLE
    assert snapshot.price_cents == 28600
    assert snapshot.available is True
    assert snapshot.image_url == _IMAGE


def test_parse_no_disponible() -> None:
    product = _product()
    product["offers"]["availability"] = "http://schema.org/OutOfStock"
    snapshot = STORE.parse(200, _html(product), _URL)
    assert snapshot.title == "Móvil de prueba"
    assert snapshot.available is False
    assert snapshot.price_cents is None


@pytest.mark.parametrize("status", [403, 429, 503])
def test_parse_blocked(status: int) -> None:
    with pytest.raises(Blocked):
        STORE.parse(status, "<html></html>", _URL)


def test_parse_muro_anti_bots_200() -> None:
    with pytest.raises(Blocked):
        STORE.parse(200, "<!-- cf-chl -->", _URL)


@pytest.mark.parametrize("status", [404, 410])
def test_parse_not_found(status: int) -> None:
    with pytest.raises(ProductNotFound):
        STORE.parse(status, "<html></html>", _URL)


def test_parse_otro_estado() -> None:
    with pytest.raises(ParseError):
        STORE.parse(500, _html(_product()), _URL)


def test_parse_200_irreconocible_dice_tienda_y_url() -> None:
    with pytest.raises(ParseError) as error:
        STORE.parse(200, _html(None), _URL)
    assert "Back Market" in str(error.value)
    assert _URL in str(error.value)
