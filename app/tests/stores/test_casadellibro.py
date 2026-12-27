"""Pruebas del módulo `casadellibro`."""

import gzip
import json
from pathlib import Path

import pytest

from rastro.stores import get_store
from rastro.stores.base import Blocked, ParseError, ProductNotFound, UnsupportedUrl
from rastro.stores.casadellibro import STORE, CasaDelLibroStore

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_URL = (
    "https://www.casadellibro.com/"
    "libro-el-gran-libro-de-karlos-arguinano/9788408327349/18585789"
)
_TITLE = "El gran libro de Karlos Arguiñano"
_IMAGE = "https://imagessl9.casadellibro.com/a/l/t5/49/9788408327349.jpg"


def _fixture() -> str:
    path = _FIXTURES / "casadellibro" / "ficha.html.gz"
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return handle.read()


def _html(book: dict | None) -> str:
    if book is None:
        return "<html><body>vacío</body></html>"
    return (
        "<html><head>"
        f'<script type="application/ld+json">{json.dumps(book)}</script>'
        "</head><body></body></html>"
    )


def _book(availability: str = "https://schema.org/InStock") -> dict:
    return {
        "@type": "Book",
        "name": "Libro de prueba",
        "image": {"@type": "ImageObject", "contentUrl": "https://img.ejemplo.es/l.jpg"},
        "workExample": [
            {
                "@type": ["Product", "Book"],
                "offers": [
                    {
                        "@type": "Offer",
                        "Price": "24.60",
                        "priceCurrency": "EUR",
                        "availability": availability,
                    }
                ],
            }
        ],
    }


def test_identidad_y_registro() -> None:
    assert isinstance(STORE, CasaDelLibroStore)
    assert STORE.id == "casadellibro"
    assert STORE.name == "Casa del Libro"
    assert get_store("casadellibro") is STORE


@pytest.mark.parametrize(
    "url",
    [
        "https://www.casadellibro.com/libro-x/9788408327349/1",
        "https://casadellibro.com/libro-x/9788408327349/1",
        "http://WWW.CASADELLIBRO.COM/libro-x/9788408327349/1",
    ],
)
def test_matches_true(url: str) -> None:
    assert STORE.matches(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.amazon.es/libro-x/9788408327349/1",
        "https://www.casadellibro.pt/libro-x/9788408327349/1",
        "ftp://www.casadellibro.com/libro-x/9788408327349/1",
    ],
)
def test_matches_false(url: str) -> None:
    assert not STORE.matches(url)


def test_canonical_url_sin_query() -> None:
    raw = (
        "http://casadellibro.com/libro-ejemplo/9788408327349/18585789"
        "?utm_source=x#resenas"
    )
    assert STORE.canonical_url(raw) == (
        "https://www.casadellibro.com/libro-ejemplo/9788408327349/18585789"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://www.casadellibro.com/",
        "https://www.casadellibro.com/libro-ejemplo/9788408327349",
        "https://www.casadellibro.com/libro-ejemplo/abc/18585789",
        "https://www.casadellibro.com/libro-ejemplo/9788408327349/abc",
        "https://www.amazon.es/libro-ejemplo/9788408327349/18585789",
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
    assert snapshot.price_cents == 2460
    assert snapshot.available is True
    assert snapshot.image_url == _IMAGE


def test_parse_no_disponible() -> None:
    book = _book(availability="https://schema.org/OutOfStock")
    snapshot = STORE.parse(200, _html(book), _URL)
    assert snapshot.title == "Libro de prueba"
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
        STORE.parse(500, _html(_book()), _URL)


def test_parse_200_irreconocible_dice_tienda_y_url() -> None:
    with pytest.raises(ParseError) as error:
        STORE.parse(200, _html(None), _URL)
    assert "Casa del Libro" in str(error.value)
    assert _URL in str(error.value)


def test_parse_sin_book_es_irreconocible() -> None:
    page = (
        '<html><head><script type="application/ld+json">'
        '{"@type":"Product"}</script></head></html>'
    )
    with pytest.raises(ParseError):
        STORE.parse(200, page, _URL)


@pytest.mark.parametrize("examples", [[], [{"@type": "Book", "offers": None}]])
def test_parse_sin_ninguna_oferta_es_error(examples: list) -> None:
    book = _book()
    book["workExample"] = examples
    with pytest.raises(ParseError, match="ninguna oferta"):
        STORE.parse(200, _html(book), _URL)


def _edition(isbn: str, price: str) -> dict:
    return {
        "@type": ["Product", "Book"],
        "isbn": isbn,
        "offers": [
            {
                "@type": "Offer",
                "Price": price,
                "priceCurrency": "EUR",
                "availability": "https://schema.org/InStock",
            }
        ],
    }


def test_parse_varias_ediciones_elige_la_del_isbn_del_enlace() -> None:
    book = _book()
    book["workExample"] = [
        _edition("9788408327349", "10.00"),
        _edition("9780000000001", "20.00"),
    ]
    url = "https://www.casadellibro.com/libro-x/9780000000001/99"
    snapshot = STORE.parse(200, _html(book), url)
    assert snapshot.price_cents == 2000


def test_parse_varias_ediciones_sin_isbn_coincidente_como_antes() -> None:
    book = _book()
    book["workExample"] = [
        _edition("9788408327349", "10.00"),
        _edition("9780000000001", "20.00"),
    ]
    url = "https://www.casadellibro.com/libro-x/9780000000999/99"
    snapshot = STORE.parse(200, _html(book), url)
    assert snapshot.price_cents == 1000
