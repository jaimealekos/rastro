"""Pruebas del módulo `todocoleccion` (tienda de precio)."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from rastro.fetcher import _decode
from rastro.stores import all_stores, find_store
from rastro.stores.base import (
    Blocked,
    ParseError,
    ProductNotFound,
    UnsupportedUrl,
)
from rastro.stores.todocoleccion import STORE, TodocoleccionStore

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "todocoleccion"
_FIXED = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
_URL = "https://www.todocoleccion.net/tebeos-bruguera/x~x414163204"


def _fixture(name: str) -> str:
    """Lee un fixture real y lo decodifica como el fetcher."""
    content = (_FIXTURES / f"{name}.html").read_bytes()
    return _decode(content, {"Content-Type": "text/html; charset=utf-8"})


@pytest.fixture
def store() -> TodocoleccionStore:
    """Tienda con reloj fijo para que la subasta sea determinista."""
    return TodocoleccionStore(clock=lambda: _FIXED)


def test_store_identity() -> None:
    assert isinstance(STORE, TodocoleccionStore)
    assert STORE.id == "todocoleccion"
    assert STORE.name == "todocoleccion"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.todocoleccion.net/tebeos-bruguera/x~x414163204",
        "https://todocoleccion.net/x~x123",
        "http://www.todocoleccion.net/a/b~x1",
        "https://WWW.TODOCOLECCION.NET/x~x9?x=1#top",
    ],
)
def test_matches_true(url: str) -> None:
    assert STORE.matches(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.todocoleccion.net/buscador?bu=tintin",
        "https://www.todocoleccion.net/s/coleccionismo",
        "https://www.pccomponentes.com/roborock-q10vf",
        "ftp://www.todocoleccion.net/x~x1",
    ],
)
def test_matches_false(url: str) -> None:
    assert not STORE.matches(url)


def test_canonical_url_normalizes() -> None:
    assert (
        STORE.canonical_url(
            "https://todocoleccion.net/tebeos-bruguera/x~x414163204?utm=x#top"
        )
        == "https://www.todocoleccion.net/tebeos-bruguera/x~x414163204"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://www.todocoleccion.net/buscador?bu=tintin",
        "https://www.todocoleccion.net/s/coleccionismo",
        "https://www.amazon.es/dp/B0D8LHH8CX",
    ],
)
def test_canonical_url_unsupported(url: str) -> None:
    with pytest.raises(UnsupportedUrl):
        STORE.canonical_url(url)


def test_request_for_devuelve_la_url_sin_extras() -> None:
    request = STORE.request_for(_URL)
    assert request.url == _URL
    assert request.headers == {}
    assert request.auth is None


def test_parse_subasta(store: TodocoleccionStore) -> None:
    snapshot = store.parse(200, _fixture("lote_subasta"), _URL)
    assert snapshot.title == "tintin panini sobre de cromos sin abrir cerrado"
    assert snapshot.price_cents == 300
    assert snapshot.available is True
    assert snapshot.image_url is not None
    assert snapshot.seller == "jvall"
    assert snapshot.auction_ends_at == _FIXED + timedelta(
        days=5, hours=18, minutes=26
    )


def test_parse_venta_directa(store: TodocoleccionStore) -> None:
    snapshot = store.parse(200, _fixture("lote_fijo"), _URL)
    assert snapshot.title == "SELECCIONES TINTIN TOMO Nº 3 BRUGUERA 11 AL 15"
    assert snapshot.price_cents == 2500
    assert snapshot.available is True
    assert snapshot.seller == "jlcoleccion"
    assert snapshot.auction_ends_at is None


@pytest.mark.parametrize("status", [404, 410])
def test_parse_not_found(status: int) -> None:
    with pytest.raises(ProductNotFound):
        STORE.parse(status, "<html></html>", _URL)


@pytest.mark.parametrize("status", [403, 429, 503, 500])
def test_parse_blocked_status(status: int) -> None:
    with pytest.raises(Blocked):
        STORE.parse(status, "<html></html>", _URL)


def test_parse_basura_es_error_de_maqueta() -> None:
    with pytest.raises(ParseError):
        STORE.parse(200, "<html><body>nada</body></html>", _URL)


def _page_with_offers(offers: object) -> str:
    product = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": "Lote de prueba",
        "offers": offers,
    }
    return (
        "<html><head>"
        f'<script type="application/ld+json">{json.dumps(product)}</script>'
        "</head><body></body></html>"
    )


def test_parse_offers_en_lista_usa_la_primera_oferta_objeto() -> None:
    offers = [
        None,
        "texto",
        {
            "price": "12.50",
            "priceCurrency": "EUR",
            "availability": "https://schema.org/InStock",
        },
        {
            "price": "99.00",
            "priceCurrency": "EUR",
            "availability": "https://schema.org/InStock",
        },
    ]
    snapshot = STORE.parse(200, _page_with_offers(offers), _URL)
    assert snapshot.price_cents == 1250
    assert snapshot.available is True


def test_parse_sin_oferta_utilizable_es_no_disponible() -> None:
    for offers in (None, [None, "texto"]):
        snapshot = STORE.parse(200, _page_with_offers(offers), _URL)
        assert (snapshot.price_cents, snapshot.available) == (None, False)


def test_importing_package_registers_store() -> None:
    assert "todocoleccion" in [store.id for store in all_stores()]
    assert find_store(_URL).id == "todocoleccion"
