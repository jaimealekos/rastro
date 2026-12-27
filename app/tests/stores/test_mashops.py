"""Pruebas del módulo `mashops` (tienda de precio)."""

import gzip
from functools import lru_cache
from pathlib import Path

import pytest

from rastro.stores import get_store
from rastro.stores.base import Blocked, ParseError, ProductNotFound, UnsupportedUrl
from rastro.stores.mashops import STORE, MashopsStore

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mashops"
_URL = "https://www.ma-shops.com/barcala/item.php?id=5795254"


@lru_cache(maxsize=None)
def _fixture() -> str:
    """Lee la ficha HTML comprimida."""
    with gzip.open(_FIXTURES / "ficha.html.gz", "rt", encoding="utf-8") as f:
        return f.read()


def test_store_identity() -> None:
    assert isinstance(STORE, MashopsStore)
    assert STORE.id == "mashops"
    assert STORE.name == "MA-Shops"


def test_registro_importa_la_tienda() -> None:
    assert get_store("mashops") is STORE


def test_matches_y_canonical_url() -> None:
    assert STORE.matches("http://ma-shops.com/barcala/item.php?id=5795254")
    assert STORE.matches("https://www.ma-shops.com/barcala/item.php?id=5795254")
    assert STORE.canonical_url(
        "http://ma-shops.com/barcala/item.php?id=5795254&curr=USD#x"
    ) == _URL


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/barcala/item.php?id=5795254",
        "https://www.ma-shops.com/barcala/index.php?id=5795254",
        "https://www.ma-shops.com/barcala/item.php",
        "https://www.ma-shops.com/barcala/item.php?id=abc",
        "https://www.ma-shops.com/item.php?id=5795254",
    ],
)
def test_enlaces_no_validos(url: str) -> None:
    with pytest.raises(UnsupportedUrl):
        STORE.canonical_url(url)


def test_request_for_usa_la_url_tal_cual() -> None:
    assert STORE.request_for(_URL).url == _URL


def test_parse_ficha() -> None:
    snapshot = STORE.parse(200, _fixture(), _URL)
    assert snapshot.title == (
        "Madrid 5 pesetas 1871 *18-73* 1871-1873 Amadeo I aVF"
    )
    assert snapshot.price_cents == 38500
    assert snapshot.available is True
    assert snapshot.image_url == (
        "https://img.ma-shops.com/barcala/pic/combined5795254.jpg"
    )
    assert snapshot.seller == "Numismatica Barcala"
    assert snapshot.auction_ends_at is None


def test_parse_no_disponible() -> None:
    html = _fixture().replace(
        "http://schema.org/InStock", "http://schema.org/OutOfStock"
    )
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.available is False
    assert snapshot.price_cents is None
    assert snapshot.title == (
        "Madrid 5 pesetas 1871 *18-73* 1871-1873 Amadeo I aVF"
    )


def test_parse_precio_en_otra_moneda_es_none() -> None:
    html = _fixture().replace("content='EUR'", "content='USD'")
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.price_cents is None
    assert snapshot.available is False


def test_parse_200_irreconocible_es_error_con_tienda_y_url() -> None:
    with pytest.raises(ParseError) as excinfo:
        STORE.parse(200, "<html><body>nada</body></html>", _URL)
    message = str(excinfo.value)
    assert "MA-Shops" in message
    assert _URL in message


@pytest.mark.parametrize("status", [403, 429, 503])
def test_parse_blocked(status: int) -> None:
    with pytest.raises(Blocked):
        STORE.parse(status, "", _URL)


@pytest.mark.parametrize("status", [404, 410])
def test_parse_no_encontrado(status: int) -> None:
    with pytest.raises(ProductNotFound):
        STORE.parse(status, "", _URL)


def test_parse_otro_estado_es_error() -> None:
    with pytest.raises(ParseError):
        STORE.parse(500, "", _URL)
