"""Pruebas del módulo `wallapop` (tienda de precio)."""

import json
import re
from pathlib import Path

import pytest

from rastro.stores import all_stores, find_store
from rastro.stores.base import (
    Blocked,
    ParseError,
    ProductNotFound,
    UnsupportedUrl,
)
from rastro.stores.wallapop import STORE, WallapopStore

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "wallapop"
_URL = "https://es.wallapop.com/item/tintin-vuelo-714-para-sidney-1312089646"
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def _item_html() -> str:
    """HTML real de la ficha."""
    return (_FIXTURES / "item.html").read_text(encoding="utf-8")


def _next_data(html: str) -> dict:
    """Objeto JSON del `__NEXT_DATA__` del HTML."""
    match = _NEXT_DATA_RE.search(html)
    assert match is not None
    return json.loads(match.group(1))


def _html_with_flags(**flags: bool) -> str:
    """Ficha con banderas de `flags` modificadas."""
    data = _next_data(_item_html())
    item = data["props"]["pageProps"]["item"]
    item["flags"].update(flags)
    payload = json.dumps(data)
    return f'<html><script id="__NEXT_DATA__">{payload}</script></html>'


def test_store_identity() -> None:
    assert isinstance(STORE, WallapopStore)
    assert STORE.id == "wallapop"
    assert STORE.name == "Wallapop"


def test_importing_package_registers_store() -> None:
    assert "wallapop" in [store.id for store in all_stores()]
    assert find_store(_URL).id == "wallapop"


@pytest.mark.parametrize(
    "url",
    [
        "https://es.wallapop.com/item/tintin-vuelo-714-para-sidney-1312089646",
        "https://wallapop.com/item/cosa-123",
        "https://es.wallapop.com/item/cosa-123/",
        "https://es.wallapop.com/item/cosa-123?utm=x#top",
    ],
)
def test_matches_true(url: str) -> None:
    assert STORE.matches(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://es.wallapop.com/",
        "https://es.wallapop.com/catalog?keywords=tintin",
        "https://es.wallapop.com/item/",
        "https://www.amazon.es/dp/B0D8LHH8CX",
        "https://otra.wallapop.com/item/cosa-1",
    ],
)
def test_matches_false(url: str) -> None:
    assert not STORE.matches(url)


def test_canonical_url_normalizes() -> None:
    assert (
        STORE.canonical_url("https://wallapop.com/item/cosa-123?utm=x#top")
        == "https://es.wallapop.com/item/cosa-123"
    )


def test_canonical_url_unsupported() -> None:
    with pytest.raises(UnsupportedUrl):
        STORE.canonical_url("https://es.wallapop.com/catalog?keywords=tintin")


def test_request_for_devuelve_la_url_sin_extras() -> None:
    request = STORE.request_for(_URL)
    assert request.url == _URL
    assert request.headers == {}
    assert request.auth is None


def test_parse_ficha_disponible() -> None:
    snapshot = STORE.parse(200, _item_html(), _URL)
    assert snapshot.title == "Tintín. Vuelo 714 para Sidney."
    assert snapshot.price_cents == 600
    assert snapshot.available is True
    assert snapshot.seller == "qzm4yw48e1zv"
    assert snapshot.image_url == (
        "https://cdn.wallapop.com/images/10420/lp/6m/__/"
        "c10420p1312089646/i6791506412.jpg?pictureSize=W640"
    )
    assert snapshot.auction_ends_at is None


def test_parse_vendida_no_disponible() -> None:
    snapshot = STORE.parse(200, _html_with_flags(sold=True), _URL)
    assert snapshot.available is False
    assert snapshot.price_cents is None


def test_parse_caducada_no_disponible() -> None:
    snapshot = STORE.parse(200, _html_with_flags(expired=True), _URL)
    assert snapshot.available is False
    assert snapshot.price_cents is None


def test_parse_reservada_sigue_disponible() -> None:
    snapshot = STORE.parse(200, _html_with_flags(reserved=True), _URL)
    assert snapshot.available is True
    assert snapshot.price_cents == 600


@pytest.mark.parametrize("status", [404, 410])
def test_parse_not_found(status: int) -> None:
    with pytest.raises(ProductNotFound):
        STORE.parse(status, "<html></html>", _URL)


@pytest.mark.parametrize("status", [403, 429, 503])
def test_parse_blocked_status(status: int) -> None:
    with pytest.raises(Blocked):
        STORE.parse(status, "<html></html>", _URL)


def test_parse_basura_es_error_de_maqueta() -> None:
    with pytest.raises(ParseError):
        STORE.parse(200, "<html><body>nada</body></html>", _URL)


def test_parse_next_data_sin_item_es_error() -> None:
    html = '<html><script id="__NEXT_DATA__">{"props":{}}</script></html>'
    with pytest.raises(ParseError):
        STORE.parse(200, html, _URL)


def test_parse_precio_en_otra_moneda_es_error() -> None:
    data = _next_data(_item_html())
    data["props"]["pageProps"]["item"]["price"]["cash"]["currency"] = "USD"
    html = f'<html><script id="__NEXT_DATA__">{json.dumps(data)}</script></html>'
    with pytest.raises(ParseError) as error:
        STORE.parse(200, html, _URL)
    mensaje = str(error.value)
    assert "USD" in mensaje
    assert "Rastro solo trabaja en euros" in mensaje
