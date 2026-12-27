"""Pruebas del módulo `elcorteingles`."""

import gzip
import json
from pathlib import Path

import pytest

from rastro.stores import get_store
from rastro.stores.base import Blocked, ParseError, ProductNotFound, UnsupportedUrl
from rastro.stores.elcorteingles import STORE, ElCorteInglesStore

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_URL = (
    "https://www.elcorteingles.es/electronica/"
    "A45448138-8715946702780-pr-impresora-multifuncion-epson-expression-home-xp-2200-"
    "wi-fi-negro/"
)
_TITLE = "Impresora Multifunción Epson Expression Home XP-2200, Wi-Fi - Negro"
_IMAGE = "https://dam.elcorteingles.es/producto/www-001028626007471-00.jpg"


def _fixture() -> str:
    path = _FIXTURES / "elcorteingles" / "ficha.html.gz"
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
        "name": "Producto de prueba",
        "image": "https://img.ejemplo.es/p.jpg",
        "offers": {
            "@type": "Offer",
            "price": 54.9,
            "priceCurrency": "EUR",
            "availability": "https://schema.org/InStock",
        },
    }
    product.update(extra)
    return product


def test_identidad_y_registro() -> None:
    assert isinstance(STORE, ElCorteInglesStore)
    assert STORE.id == "elcorteingles"
    assert STORE.name == "El Corte Inglés"
    assert get_store("elcorteingles") is STORE


@pytest.mark.parametrize(
    "url",
    [
        "https://www.elcorteingles.es/electronica/A123-pr-x/",
        "https://elcorteingles.es/electronica/A123-pr-x/",
        "http://WWW.ELCORTEINGLES.ES/electronica/A123-pr-x/",
    ],
)
def test_matches_true(url: str) -> None:
    assert STORE.matches(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.amazon.es/electronica/A123-pr-x/",
        "https://www.elcorteingles.pt/electronica/A123-pr-x/",
        "ftp://www.elcorteingles.es/electronica/A123-pr-x/",
    ],
)
def test_matches_false(url: str) -> None:
    assert not STORE.matches(url)


def test_canonical_url_barra_final_sin_query() -> None:
    raw = (
        "http://elcorteingles.es/electronica/A123-pr-producto"
        "?utm_source=x#detalle"
    )
    assert STORE.canonical_url(raw) == (
        "https://www.elcorteingles.es/electronica/A123-pr-producto/"
    )


def test_canonical_url_sin_ean() -> None:
    raw = "https://www.elcorteingles.es/hogar/A4567-mi-producto/"
    assert STORE.canonical_url(raw) == (
        "https://www.elcorteingles.es/hogar/A4567-mi-producto/"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://www.elcorteingles.es/",
        "https://www.elcorteingles.es/electronica/",
        "https://www.elcorteingles.es/electronica/B45448138-pr-producto/",
        "https://www.elcorteingles.es/electronica/A45448138/",
        "https://www.amazon.es/electronica/A45448138-pr-producto/",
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
    assert snapshot.price_cents == 5490
    assert snapshot.available is True
    assert snapshot.image_url == _IMAGE


def test_parse_no_disponible() -> None:
    product = _product()
    product["offers"]["availability"] = "https://schema.org/OutOfStock"
    snapshot = STORE.parse(200, _html(product), _URL)
    assert snapshot.title == "Producto de prueba"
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
    assert "El Corte Inglés" in str(error.value)
    assert _URL in str(error.value)
