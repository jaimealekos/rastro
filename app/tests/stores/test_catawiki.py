"""Pruebas de la tienda `catawiki`."""

import gzip
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from rastro.stores import find_store, get_store
from rastro.stores.base import (
    Blocked,
    ParseError,
    ProductNotFound,
    UnsupportedUrl,
)
from rastro.stores.catawiki import STORE, CatawikiStore

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "catawiki"
_URL = (
    "https://www.catawiki.com/es/l/"
    "109689735-italia-saboya-vittorio-amedeo-iii-1773-1796-doppia-1786"
)


def _fixture(name: str) -> str:
    """Lee un fixture real comprimido con gzip."""
    with gzip.open(_FIXTURES / f"{name}.html.gz") as handle:
        return handle.read().decode("utf-8")


def _page_html(page_props: dict) -> str:
    """HTML mínimo con `__NEXT_DATA__`."""
    data = {"props": {"pageProps": page_props}}
    return (
        '<html><body><script id="__NEXT_DATA__" type="application/json">'
        f"{json.dumps(data)}</script></body></html>"
    )


def test_store_identity() -> None:
    assert isinstance(STORE, CatawikiStore)
    assert STORE.id == "catawiki"
    assert STORE.name == "Catawiki"


def test_registro_importa_la_tienda() -> None:
    assert get_store("catawiki") is STORE
    assert find_store(_URL) is STORE


@pytest.mark.parametrize(
    "url",
    [
        _URL,
        "https://catawiki.com/es/l/109689735-italia-saboya-vittorio-amedeo-iii-1773-1796-doppia-1786",
        "https://www.catawiki.com/en/l/123-cosa",
        "http://www.catawiki.com/es/l/123-cosa/?utm_source=x",
    ],
)
def test_matches_true(url: str) -> None:
    assert STORE.matches(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.catawiki.com/es/",
        "https://www.catawiki.com/es/l/109689735",
        "https://www.catawiki.com/es/l/",
        "https://www.otra.com/es/l/123-cosa",
        "ftp://www.catawiki.com/es/l/123-cosa",
    ],
)
def test_matches_false(url: str) -> None:
    assert not STORE.matches(url)


def test_canonical_url_normalizes() -> None:
    assert (
        STORE.canonical_url(
            "https://catawiki.com/en/l/109689735-italia-saboya?utm_source=x#top"
        )
        == "https://www.catawiki.com/es/l/109689735-italia-saboya"
    )
    assert (
        STORE.canonical_url(
            "https://www.catawiki.com/es/l/109689735-italia-saboya/"
        )
        == "https://www.catawiki.com/es/l/109689735-italia-saboya"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://www.catawiki.com/es/",
        "https://www.catawiki.com/es/l/109689735",
        "https://www.amazon.es/dp/B0D8LHH8CX",
    ],
)
def test_canonical_url_unsupported(url: str) -> None:
    with pytest.raises(UnsupportedUrl):
        STORE.canonical_url(url)


def test_parse_ficha() -> None:
    snapshot = STORE.parse(200, _fixture("ficha"), _URL)
    assert snapshot.title == (
        "Italia, Saboya Vittorio Amedeo III (1773-1796). Doppia 1786"
    )
    assert snapshot.price_cents == 40000
    assert snapshot.available is True
    assert snapshot.seller == "Numismatica Italia"
    assert snapshot.auction_ends_at == datetime(
        2026, 12, 29, 20, 2, 56, tzinfo=timezone.utc
    )
    assert snapshot.image_url is None


def test_parse_usa_start_bid_si_current_es_null() -> None:
    html = _page_html(
        {
            "lotDetailsData": {"lotTitle": "Lote", "sellerInfo": {"sellerName": "V"}},
            "biddingBlockResponse": {
                "biddingEndTime": 1798574576000,
                "closed": False,
                "localizedCurrentBidAmount": None,
                "localizedStartBidAmount": 420,
            },
        }
    )
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.price_cents == 42000
    assert snapshot.available is True


def test_parse_importe_decimal() -> None:
    html = _page_html(
        {
            "lotDetailsData": {"lotTitle": "Lote"},
            "biddingBlockResponse": {
                "biddingEndTime": 1798574576000,
                "closed": False,
                "localizedCurrentBidAmount": 12.5,
            },
        }
    )
    assert STORE.parse(200, html, _URL).price_cents == 1250


@pytest.mark.parametrize(
    "page_props",
    [
        {
            "lotDetailsData": {"lotTitle": "Lote", "isClosed": True},
            "biddingBlockResponse": {
                "biddingEndTime": 1798574576000,
                "closed": False,
                "localizedCurrentBidAmount": 400,
            },
        },
        {
            "lotDetailsData": {"lotTitle": "Lote"},
            "biddingBlockResponse": {
                "biddingEndTime": 1798574576000,
                "closed": True,
                "localizedCurrentBidAmount": 400,
            },
        },
    ],
)
def test_parse_cerrado_no_disponible(page_props: dict) -> None:
    snapshot = STORE.parse(200, _page_html(page_props), _URL)
    assert snapshot.available is False
    assert snapshot.price_cents is None
    assert snapshot.title == "Lote"


def test_parse_no_usa_ldschema_como_precio() -> None:
    html = _page_html(
        {
            "lotDetailsData": {
                "lotTitle": "Lote",
                "seo": {"ldSchema": {"offers": {"price": 3200, "priceCurrency": "EUR"}}},
            },
            "biddingBlockResponse": {
                "closed": False,
                "localizedCurrentBidAmount": 400,
            },
        }
    )
    assert STORE.parse(200, html, _URL).price_cents == 40000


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


def test_parse_sin_titulo_es_error() -> None:
    html = _page_html(
        {
            "lotDetailsData": {},
            "biddingBlockResponse": {"localizedStartBidAmount": 10},
        }
    )
    with pytest.raises(ParseError):
        STORE.parse(200, html, _URL)


def test_parse_otro_estado_es_error() -> None:
    with pytest.raises(ParseError):
        STORE.parse(500, "", _URL)


def test_parse_importes_en_otra_moneda_es_error() -> None:
    html = _page_html(
        {
            "lotDetailsData": {"lotTitle": "Lote"},
            "biddingBlockResponse": {"localizedStartBidAmount": 10},
            "userData": {"currencyCode": "USD"},
        }
    )
    with pytest.raises(ParseError, match="USD"):
        STORE.parse(200, html, _URL)
