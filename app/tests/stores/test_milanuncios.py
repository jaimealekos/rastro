"""Pruebas del módulo `milanuncios` (tienda de precio)."""

import gzip
import json
from functools import lru_cache
from pathlib import Path

import pytest

from rastro.stores import get_store
from rastro.stores.base import Blocked, ParseError, ProductNotFound, UnsupportedUrl
from rastro.stores.milanuncios import STORE, MilanunciosStore

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "milanuncios"
_URL = (
    "https://www.milanuncios.com/monedas-de-coleccion/"
    "compro-monedas-de-oro-espanolas-320349408.htm"
)


@lru_cache(maxsize=None)
def _fixture() -> str:
    """Lee la ficha HTML comprimida."""
    with gzip.open(_FIXTURES / "ficha.html.gz", "rt", encoding="utf-8") as f:
        return f.read()


def _props_html(data: dict) -> str:
    """Página mínima con `window.__INITIAL_PROPS__ = JSON.parse("...")`."""
    inner = json.dumps(data, ensure_ascii=False)
    return (
        "<html><body><script>"
        f"window.__INITIAL_PROPS__ = JSON.parse({json.dumps(inner)})"
        "</script></body></html>"
    )


def test_store_identity() -> None:
    assert isinstance(STORE, MilanunciosStore)
    assert STORE.id == "milanuncios"
    assert STORE.name == "Milanuncios"


def test_registro_importa_la_tienda() -> None:
    assert get_store("milanuncios") is STORE


def test_matches_y_canonical_url() -> None:
    assert STORE.matches("http://milanuncios.com/monedas/x-1.htm")
    assert STORE.canonical_url(
        "https://www.milanuncios.com/monedas-de-coleccion/"
        "compro-monedas-de-oro-espanolas-320349408.htm?foo=1#x"
    ) == _URL


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/monedas/x-1.htm",
        "https://www.milanuncios.com/anuncios/?s=moneda",
        "https://www.milanuncios.com/monedas-de-coleccion/algo.htm",
        "https://www.milanuncios.com/monedas-de-coleccion/a/b-1.htm",
    ],
)
def test_enlaces_no_validos(url: str) -> None:
    with pytest.raises(UnsupportedUrl):
        STORE.canonical_url(url)


def test_request_for_usa_la_url_tal_cual() -> None:
    assert STORE.request_for(_URL).url == _URL


def test_parse_ficha() -> None:
    snapshot = STORE.parse(200, _fixture(), _URL)
    assert snapshot.title == "Compro monedas de oro españolas"
    assert snapshot.price_cents == 1000000
    assert snapshot.available is True
    assert snapshot.image_url == (
        "https://images.milanuncios.com/api/v1/ma-ad-media-pro/images/"
        "4c0f6ff7-2e6d-4fdf-9072-cdc4edb28b78?rule=hw545"
    )
    assert snapshot.seller == "15107706"
    assert snapshot.auction_ends_at is None


def test_parse_sin_precio_no_disponible() -> None:
    data = {
        "ad": {
            "title": "Anuncio sin precio",
            "images": ["images.milanuncios.com/api/v1/a.jpg"],
            "author": {"id": 42},
        }
    }
    snapshot = STORE.parse(200, _props_html(data), _URL)
    assert snapshot.title == "Anuncio sin precio"
    assert snapshot.price_cents is None
    assert snapshot.available is False
    assert snapshot.image_url == "https://images.milanuncios.com/api/v1/a.jpg?rule=hw545"
    assert snapshot.seller == "42"


def test_parse_imagen_con_query_no_anade_rule() -> None:
    data = {
        "ad": {
            "title": "Anuncio con foto",
            "images": ["images.milanuncios.com/api/v1/a.jpg?rule=hw1200"],
        }
    }
    snapshot = STORE.parse(200, _props_html(data), _URL)
    assert snapshot.image_url == (
        "https://images.milanuncios.com/api/v1/a.jpg?rule=hw1200"
    )


def test_parse_200_irreconocible_es_error_con_tienda_y_url() -> None:
    with pytest.raises(ParseError) as excinfo:
        STORE.parse(200, "<html><body>nada</body></html>", _URL)
    message = str(excinfo.value)
    assert "Milanuncios" in message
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
