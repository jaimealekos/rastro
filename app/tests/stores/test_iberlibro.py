"""Pruebas del módulo `iberlibro` (tienda de precio)."""

import gzip
import json
from pathlib import Path

import pytest

from rastro.stores import get_store
from rastro.stores.base import Blocked, ParseError, ProductNotFound, UnsupportedUrl
from rastro.stores.iberlibro import STORE, IberLibroStore

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_URL = (
    "https://www.iberlibro.com/"
    "Episodios-nacionales-IV-Aita-Tettauen-Benito/32583182684/bd"
)
_TITLE = "Episodios nacionales IV Aita Tettauen"
_IMAGE = "https://pictures.abebooks.com/inventory/32583182684._SL300_.jpg"


def _fixture() -> str:
    path = _FIXTURES / "iberlibro" / "ficha.html.gz"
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
        "name": "Libro de prueba",
        "image": "https://img.ejemplo.es/b.jpg",
        "offers": {
            "@type": "Offer",
            "price": 28.13,
            "priceCurrency": "EUR",
            "availability": "https://schema.org/InStock",
            "seller": {"@type": "Organization", "name": "Home-set"},
        },
    }
    product.update(extra)
    return product


def test_identidad_y_registro() -> None:
    assert isinstance(STORE, IberLibroStore)
    assert STORE.id == "iberlibro"
    assert STORE.name == "IberLibro"
    assert get_store("iberlibro") is STORE


@pytest.mark.parametrize(
    "url",
    [
        "https://www.iberlibro.com/Episodios-nacionales/32583182684/bd",
        "https://iberlibro.com/Episodios-nacionales/32583182684/bd",
        "http://WWW.IBERLIBRO.COM/Episodios-nacionales/32583182684/bd",
    ],
)
def test_matches_true(url: str) -> None:
    assert STORE.matches(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.amazon.es/Episodios-nacionales/32583182684/bd",
        "https://www.iberlibro.pt/Episodios-nacionales/32583182684/bd",
        "ftp://www.iberlibro.com/Episodios-nacionales/32583182684/bd",
    ],
)
def test_matches_false(url: str) -> None:
    assert not STORE.matches(url)


def test_canonical_url_sin_query() -> None:
    raw = (
        "http://iberlibro.com/Episodios-nacionales/32583182684/bd"
        "?utm_source=x#detalle"
    )
    assert STORE.canonical_url(raw) == (
        "https://www.iberlibro.com/Episodios-nacionales/32583182684/bd"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://www.iberlibro.com/",
        "https://www.iberlibro.com/Home-set-Mannheim/89800459/sf",
        "https://www.iberlibro.com/Episodios-nacionales/32583182684",
        "https://www.iberlibro.com/Episodios-nacionales/abc/bd",
        "https://www.amazon.es/Episodios-nacionales/32583182684/bd",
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
    assert snapshot.price_cents == 2813
    assert snapshot.available is True
    assert snapshot.image_url == _IMAGE
    assert snapshot.seller == "Home-set"


def test_parse_no_disponible() -> None:
    product = _product()
    product["offers"]["availability"] = "https://schema.org/OutOfStock"
    snapshot = STORE.parse(200, _html(product), _URL)
    assert snapshot.title == "Libro de prueba"
    assert snapshot.available is False
    assert snapshot.price_cents is None
    assert snapshot.seller == "Home-set"


def test_parse_imagen_relativa_a_absoluta() -> None:
    product = _product(image="/img/b.jpg")
    snapshot = STORE.parse(200, _html(product), _URL)
    assert snapshot.image_url == "https://www.iberlibro.com/img/b.jpg"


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
    assert "IberLibro" in str(error.value)
    assert _URL in str(error.value)
