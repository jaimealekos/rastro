"""Pruebas del módulo `stores_base`."""

from collections.abc import Iterator
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from types import ModuleType

import pytest

import rastro.stores as stores
from rastro.stores import all_stores, find_store, get_store, register
from rastro.stores.base import (
    Snapshot,
    UnsupportedUrl,
    clean_snapshot,
    format_eur,
    parse_decimal_price,
    parse_eur,
)


class _FakeStore:
    """Tienda falsa para las pruebas del registro."""

    def __init__(self, store_id: str, name: str, host: str) -> None:
        self.id = store_id
        self.name = name
        self._host = host

    def matches(self, url: str) -> bool:
        return self._host in url

    def canonical_url(self, url: str) -> str:
        return url

    def parse(self, status: int, html: str, url: str) -> Snapshot:
        return Snapshot(title="Producto", price_cents=None, available=False, image_url=None)


@pytest.fixture
def empty_registry() -> Iterator[ModuleType]:
    """Vacía el registro y lo restaura al terminar cada prueba."""
    original = list(stores._STORES)
    stores._STORES.clear()
    yield stores
    stores._STORES[:] = original


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1.234,56 €", 123456),
        ("227,93€", 22793),
        ("€ 5,00", 500),
        ("249 €", 24900),
        ("9,5€", 950),
        ("12\xa0345,00\xa0€", 1234500),
        ("1.299,00\u202f€", 129900),
    ],
)
def test_parse_eur(text: str, expected: int) -> None:
    assert parse_eur(text) == expected


@pytest.mark.parametrize("text", ["gratis", "", "-5,00 €", "12 abc €", "1.23,45"])
def test_parse_eur_invalid(text: str) -> None:
    with pytest.raises(ValueError, match="Precio no reconocido"):
        parse_eur(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("227.93", 22793),
        ("249", 24900),
        ("249.00", 24900),
        ("0.5", 50),
        ("10.005", 1001),
    ],
)
def test_parse_decimal_price(text: str, expected: int) -> None:
    assert parse_decimal_price(text) == expected


@pytest.mark.parametrize("text", ["abc", "", "-5", "€5"])
def test_parse_decimal_price_invalid(text: str) -> None:
    with pytest.raises(ValueError, match="Precio no reconocido"):
        parse_decimal_price(text)


@pytest.mark.parametrize(
    ("cents", "expected"),
    [
        (123456, "1.234,56\xa0€"),
        (5, "0,05\xa0€"),
        (0, "0,00\xa0€"),
        (100000000, "1.000.000,00\xa0€"),
        (-150, "-1,50\xa0€"),
    ],
)
def test_format_eur(cents: int, expected: str) -> None:
    assert format_eur(cents) == expected


def test_snapshot_is_immutable() -> None:
    snapshot = Snapshot(title="Producto", price_cents=100, available=True, image_url=None)
    with pytest.raises(FrozenInstanceError):
        snapshot.title = "Otro"


def test_snapshot_campos_opcionales_por_defecto() -> None:
    snapshot = Snapshot(title="Producto", price_cents=100, available=True, image_url=None)
    assert snapshot.auction_ends_at is None
    assert snapshot.seller is None


def test_snapshot_con_subasta_y_vendedor() -> None:
    ends = datetime(2026, 1, 1, tzinfo=timezone.utc)
    snapshot = Snapshot(
        title="Producto",
        price_cents=100,
        available=True,
        image_url=None,
        auction_ends_at=ends,
        seller="vendedor",
    )
    assert snapshot.auction_ends_at == ends
    assert snapshot.seller == "vendedor"


def test_clean_snapshot_surrogates_a_ufffd() -> None:
    snapshot = Snapshot(
        title="Tit\ud800ulo",
        price_cents=100,
        available=True,
        image_url=None,
        seller="vend\udfff",
    )
    cleaned = clean_snapshot(snapshot)
    assert cleaned.title == "Tit\ufffdulo"
    assert cleaned.seller == "vend\ufffd"
    assert cleaned.price_cents == 100
    assert cleaned.available is True


@pytest.mark.parametrize(
    ("image_url", "expected"),
    [
        ("https://ejemplo.es/i.jpg", "https://ejemplo.es/i.jpg"),
        ("http://ejemplo.es/i.jpg", "http://ejemplo.es/i.jpg"),
        ("ftp://ejemplo.es/i.jpg", None),
        ("javascript:alert(1)", None),
        ("/relativa.jpg", None),
        ("https://[x", None),
        (None, None),
    ],
)
def test_clean_snapshot_imagen_solo_http(
    image_url: str | None, expected: str | None
) -> None:
    snapshot = Snapshot(
        title="Producto", price_cents=100, available=True, image_url=image_url
    )
    assert clean_snapshot(snapshot).image_url == expected


def test_find_store_picks_correct_store(empty_registry: ModuleType) -> None:
    amazon = _FakeStore("amazon", "Amazon.es", "amazon.es")
    pccomponentes = _FakeStore("pccomponentes", "PcComponentes", "pccomponentes.com")
    register(amazon)
    register(pccomponentes)
    assert find_store("https://www.amazon.es/dp/B0") is amazon
    assert find_store("https://www.pccomponentes.com/x") is pccomponentes


def test_find_store_lists_supported_names(empty_registry: ModuleType) -> None:
    register(_FakeStore("amazon", "Amazon.es", "amazon.es"))
    register(_FakeStore("pccomponentes", "PcComponentes", "pccomponentes.com"))
    with pytest.raises(UnsupportedUrl) as exc:
        find_store("https://ejemplo.com/p")
    message = str(exc.value)
    assert "Amazon.es" in message
    assert "PcComponentes" in message


def test_get_store_unknown(empty_registry: ModuleType) -> None:
    with pytest.raises(KeyError, match="Tienda desconocida"):
        get_store("x")


def test_register_duplicate_id(empty_registry: ModuleType) -> None:
    register(_FakeStore("amazon", "Amazon.es", "amazon.es"))
    with pytest.raises(ValueError, match="Tienda repetida"):
        register(_FakeStore("amazon", "Otra", "otra.com"))


def test_all_stores_returns_copy(empty_registry: ModuleType) -> None:
    register(_FakeStore("amazon", "Amazon.es", "amazon.es"))
    copy = all_stores()
    copy.clear()
    assert len(all_stores()) == 1
