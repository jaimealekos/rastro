"""Pruebas del módulo `vinted` (tienda de precio)."""

import gzip
from functools import lru_cache
from pathlib import Path

import pytest

from rastro.stores import get_store
from rastro.stores.base import Blocked, ParseError, ProductNotFound, UnsupportedUrl
from rastro.stores.vinted import STORE, VintedStore

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "vinted"
_URL = "https://www.vinted.es/items/11289123727"


@lru_cache(maxsize=None)
def _fixture() -> str:
    """Lee la ficha HTML comprimida."""
    with gzip.open(_FIXTURES / "ficha.html.gz", "rt", encoding="utf-8") as f:
        return f.read()


def test_store_identity() -> None:
    assert isinstance(STORE, VintedStore)
    assert STORE.id == "vinted"
    assert STORE.name == "Vinted"


def test_registro_importa_la_tienda() -> None:
    assert get_store("vinted") is STORE


def test_matches_y_canonical_url() -> None:
    assert STORE.matches("http://vinted.es/items/11289123727")
    assert STORE.matches(
        "https://www.vinted.es/items/11289123727-5-pesetas-plata-1871-1871"
    )
    assert STORE.canonical_url(
        "https://www.vinted.es/items/11289123727-5-pesetas-plata-1871-1871?x=1"
    ) == _URL
    assert STORE.canonical_url("http://vinted.es/items/11289123727") == _URL


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/items/11289123727",
        "https://www.vinted.es/catalog?search_text=moneda",
        "https://www.vinted.es/items/abc",
        "https://www.vinted.es/items/11289123727/extra",
    ],
)
def test_enlaces_no_validos(url: str) -> None:
    with pytest.raises(UnsupportedUrl):
        STORE.canonical_url(url)


def test_request_for_usa_la_url_tal_cual() -> None:
    assert STORE.request_for(_URL).url == _URL


def test_parse_ficha() -> None:
    snapshot = STORE.parse(200, _fixture(), _URL)
    assert snapshot.title == "5 Pesetas PLATA 1871 *18*71"
    assert snapshot.price_cents == 5500
    assert snapshot.available is True
    assert snapshot.image_url == (
        "https://images1.vinted.net/t/01_01fe5_A2zgVm45p4AefcpnCXXAP8UB/"
        "f800/c09aedc6.webp?s=295f7c3b41342963756396e50dba44325fd4f13e"
    )
    assert snapshot.seller is None
    assert snapshot.auction_ends_at is None


def test_parse_articulo_cerrado_no_disponible() -> None:
    html = _fixture().replace(
        '\\"is_closed\\":false', '\\"is_closed\\":true', 1
    )
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.available is False
    assert snapshot.price_cents is None
    assert snapshot.title == "5 Pesetas PLATA 1871 *18*71"


def test_parse_cerrado_de_otro_item_no_afecta() -> None:
    html = _fixture().replace(
        '\\"is_closed\\":false,\\"item_id\\":\\"11289123727\\"',
        '\\"is_closed\\":true,\\"item_id\\":\\"99999999999\\"',
        1,
    )
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.available is True
    assert snapshot.price_cents == 5500


def test_parse_precio_en_otra_moneda_es_none() -> None:
    html = (
        "<html><head><script type=\"application/ld+json\">"
        '{"@type": "Product", "name": "Moneda", "offers": '
        '{"price": "10.00", "priceCurrency": "USD"}}'
        "</script></head><body><script>"
        r'self.__next_f.push([1,"{\"is_closed\":false,\"item_id\":\"5\"}"])'
        "</script></body></html>"
    )
    snapshot = STORE.parse(200, html, "https://www.vinted.es/items/5")
    assert snapshot.title == "Moneda"
    assert snapshot.price_cents is None
    assert snapshot.available is False


def test_parse_200_irreconocible_es_error_con_tienda_y_url() -> None:
    with pytest.raises(ParseError) as excinfo:
        STORE.parse(200, "<html><body>nada</body></html>", _URL)
    message = str(excinfo.value)
    assert "Vinted" in message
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


def test_parse_sin_dato_de_cierre_es_error() -> None:
    html = _fixture().replace("is_closed", "otro_campo")
    with pytest.raises(ParseError, match="a la venta"):
        STORE.parse(200, html, _URL)
