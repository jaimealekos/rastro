"""Pruebas del módulo `mediamarkt`."""

import gzip
import json
from pathlib import Path

import pytest

from rastro.stores import get_store
from rastro.stores.base import Blocked, ParseError, ProductNotFound, UnsupportedUrl
from rastro.stores.mediamarkt import STORE, MediaMarktStore

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_URL = (
    "https://www.mediamarkt.es/es/product/"
    "_impresora-multifuncion-epson-expression-home-xp-2200-inyeccion-de-tinta-27-ppm-"
    "5760-x-1440-wifi-a4-negro-1540423.html"
)
_TITLE = (
    "Impresora multifunción tinta - Epson Expression Home XP-2200, "
    "Impresión doble cara, Color, WiFi, A4, Negro"
)
_IMAGE = (
    "https://assets.mmsrg.com/isr/166325/c1/-/"
    "ASSET_MMS_98523480/fee_786_587_png"
)


def _fixture() -> str:
    path = _FIXTURES / "mediamarkt" / "ficha.html.gz"
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return handle.read()


def _html(product: dict | None) -> str:
    if product is None:
        return "<html><body>vacío</body></html>"
    buy_action = {"@type": "BuyAction", "object": product}
    return (
        "<html><head>"
        f'<script type="application/ld+json">{json.dumps(buy_action)}</script>'
        "</head><body></body></html>"
    )


def _product(**extra) -> dict:
    product = {
        "@type": "Product",
        "name": "Producto de prueba",
        "image": "https://img.ejemplo.es/p.jpg",
        "offers": {
            "@type": "Offer",
            "price": 51.9,
            "priceCurrency": "EUR",
            "availability": "https://schema.org/InStock",
        },
    }
    product.update(extra)
    return product


def test_identidad_y_registro() -> None:
    assert isinstance(STORE, MediaMarktStore)
    assert STORE.id == "mediamarkt"
    assert STORE.name == "MediaMarkt"
    assert get_store("mediamarkt") is STORE


@pytest.mark.parametrize(
    "url",
    [
        "https://www.mediamarkt.es/es/product/_x-1.html",
        "https://mediamarkt.es/es/product/_x-1.html",
        "http://WWW.MEDIAMARKT.ES/es/product/_x-1.html",
    ],
)
def test_matches_true(url: str) -> None:
    assert STORE.matches(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.pccomponentes.com/x",
        "https://www.mediamarkt.pt/es/product/_x-1.html",
        "ftp://www.mediamarkt.es/es/product/_x-1.html",
    ],
)
def test_matches_false(url: str) -> None:
    assert not STORE.matches(url)


def test_canonical_url_sin_query_ni_fragmento() -> None:
    raw = (
        "http://mediamarkt.es/es/product/_impresora-1540423.html"
        "?utm_source=x#opiniones"
    )
    assert STORE.canonical_url(raw) == (
        "https://www.mediamarkt.es/es/product/_impresora-1540423.html"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://www.mediamarkt.es/",
        "https://www.mediamarkt.es/es/category/informatica-9.html",
        "https://www.mediamarkt.es/es/product/_sin-numero.html",
        "https://www.mediamarkt.es/es/product/sin-guion-1540423.html",
        "https://www.amazon.es/es/product/_x-1540423.html",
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
    assert snapshot.price_cents == 5190
    assert snapshot.available is True
    assert snapshot.image_url == _IMAGE


def test_parse_no_disponible() -> None:
    product = _product()
    product["offers"]["availability"] = "https://schema.org/OutOfStock"
    snapshot = STORE.parse(200, _html(product), _URL)
    assert snapshot.title == "Producto de prueba"
    assert snapshot.available is False
    assert snapshot.price_cents is None


def test_parse_titulo_con_entidades_y_imagen_relativa() -> None:
    product = _product(name="  Epson &amp;\n Epson  ", image="/img/x.jpg")
    snapshot = STORE.parse(200, _html(product), _URL)
    assert snapshot.title == "Epson & Epson"
    assert snapshot.image_url == "https://www.mediamarkt.es/img/x.jpg"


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
    assert "MediaMarkt" in str(error.value)
    assert _URL in str(error.value)


def test_parse_producto_fuera_de_buyaction_es_irreconocible() -> None:
    page = (
        "<html><head>"
        f'<script type="application/ld+json">{json.dumps(_product())}</script>'
        "</head></html>"
    )
    with pytest.raises(ParseError):
        STORE.parse(200, page, _URL)
