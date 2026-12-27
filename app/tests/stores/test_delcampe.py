"""Pruebas de la tienda `delcampe`."""

import gzip
from pathlib import Path

import pytest

from rastro.stores import find_store, get_store
from rastro.stores.base import (
    Blocked,
    ParseError,
    ProductNotFound,
    UnsupportedUrl,
)
from rastro.stores.delcampe import STORE, DelcampeStore

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "delcampe"
_URL = (
    "https://www.delcampe.net/es/coleccionismo/monedas-billetes/"
    "monedas-espana-1-1931-reino/colecciones/"
    "espana-espagne-5-pesetas-1871-18-74-de-m-amadeo-i-saboya-plata-"
    "argent-24-93g-2697869858.html"
)


def _fixture(name: str) -> str:
    """Lee un fixture real comprimido con gzip."""
    with gzip.open(_FIXTURES / f"{name}.html.gz") as handle:
        return handle.read().decode("utf-8")


def test_store_identity() -> None:
    assert isinstance(STORE, DelcampeStore)
    assert STORE.id == "delcampe"
    assert STORE.name == "Delcampe"


def test_registro_importa_la_tienda() -> None:
    assert get_store("delcampe") is STORE
    assert find_store(_URL) is STORE


@pytest.mark.parametrize(
    "url",
    [
        _URL,
        "https://delcampe.net/es/coleccionismo/monedas/x-123.html",
        "http://www.delcampe.net/es/coleccionismo/sellos/x-123.html?utm=x",
    ],
)
def test_matches_true(url: str) -> None:
    assert STORE.matches(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.delcampe.net/es/coleccionismo/search?term=x",
        "https://www.delcampe.net/es/coleccionismo/x.html",
        "https://www.delcampe.net/fr/collections/x-123.html",
        "https://www.otra.com/es/coleccionismo/x-123.html",
        "ftp://www.delcampe.net/es/coleccionismo/x-123.html",
    ],
)
def test_matches_false(url: str) -> None:
    assert not STORE.matches(url)


def test_canonical_url_normalizes() -> None:
    assert (
        STORE.canonical_url(
            "https://delcampe.net/es/coleccionismo/monedas/x-2697869858.html?utm=x#top"
        )
        == "https://www.delcampe.net/es/coleccionismo/monedas/x-2697869858.html"
    )


def test_canonical_url_otro_idioma_pide_espanol() -> None:
    with pytest.raises(UnsupportedUrl, match="español"):
        STORE.canonical_url(
            "https://www.delcampe.net/fr/collections/monedas/x-2697869858.html"
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://www.delcampe.net/es/coleccionismo/search?term=x",
        "https://www.delcampe.net/es/coleccionismo/x.html",
        "https://www.amazon.es/dp/B0D8LHH8CX",
    ],
)
def test_canonical_url_unsupported(url: str) -> None:
    with pytest.raises(UnsupportedUrl):
        STORE.canonical_url(url)


def test_parse_ficha() -> None:
    snapshot = STORE.parse(200, _fixture("ficha"), _URL)
    assert snapshot.title == (
        "**ESPAÑA / ESPAGNE - 5 Pesetas 1871 (18 74) DE-M - Amadeo I "
        "Saboya - Plata / Argent 24,93g"
    )
    assert snapshot.price_cents == 5400
    assert snapshot.available is True
    assert snapshot.image_url == (
        "https://www.delcampe.net/static/img_large/auction/002/697/869/858_001.jpg"
    )
    assert snapshot.seller == "NovaKiara48"
    assert snapshot.auction_ends_at is None


def test_parse_sin_precio_no_disponible() -> None:
    html = (
        "<html><head>"
        '<meta property="og:image" content="https://img.example/x.jpg">'
        "<meta name=\"description\" content=\"Vendedor vende hasta mañana algo\">"
        "</head><body>"
        "<span data-item-title-123>  Lote   sin   precio  </span>"
        "</body></html>"
    )
    snapshot = STORE.parse(
        200, html, "https://www.delcampe.net/es/coleccionismo/x-123.html"
    )
    assert snapshot.title == "Lote sin precio"
    assert snapshot.price_cents is None
    assert snapshot.available is False
    assert snapshot.seller == "Vendedor"
    assert snapshot.image_url == "https://img.example/x.jpg"


def test_parse_precio_ilegible_no_disponible() -> None:
    html = (
        '<span data-item-title-123>Lote</span>'
        '<span data-price-container title="consultar">consultar</span>'
    )
    snapshot = STORE.parse(
        200, html, "https://www.delcampe.net/es/coleccionismo/x-123.html"
    )
    assert snapshot.price_cents is None
    assert snapshot.available is False


def test_parse_sin_titulo_es_error() -> None:
    html = '<span data-price-container title="10,00 €">10,00 €</span>'
    with pytest.raises(ParseError):
        STORE.parse(
            200, html, "https://www.delcampe.net/es/coleccionismo/x-123.html"
        )


@pytest.mark.parametrize("status", [404, 410])
def test_parse_not_found(status: int) -> None:
    with pytest.raises(ProductNotFound):
        STORE.parse(status, "", _URL)


@pytest.mark.parametrize("status", [403, 429, 503])
def test_parse_blocked(status: int) -> None:
    with pytest.raises(Blocked):
        STORE.parse(status, "", _URL)


def test_parse_muro_anti_bots_es_blocked() -> None:
    with pytest.raises(Blocked):
        STORE.parse(200, "<html>cf-chl</html>", _URL)


def test_parse_200_irreconocible_es_error() -> None:
    with pytest.raises(ParseError):
        STORE.parse(200, "<html><body>nada</body></html>", _URL)


def test_parse_otro_estado_es_error() -> None:
    with pytest.raises(ParseError):
        STORE.parse(500, "", _URL)
