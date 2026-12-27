"""Pruebas del módulo `pccomponentes`."""

import gzip
import json
from pathlib import Path

import pytest

from rastro.stores import all_stores, find_store
from rastro.stores.base import (
    Blocked,
    ParseError,
    ProductNotFound,
    UnsupportedUrl,
)
from rastro.stores.pccomponentes import STORE, PcComponentesStore

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_URL = "https://www.pccomponentes.com/roborock-q10vf"
_PRODUCT_URL = (
    "https://www.pccomponentes.com/"
    "roborock-q10vf-plus-roborock-robot-aspirador-fregasuelos-con-autovaciado-negro"
)


def _fixture(name: str) -> str:
    """Lee un fixture real comprimido con gzip."""
    with gzip.open(_FIXTURES / f"{name}.html.gz") as handle:
        return handle.read().decode("utf-8")


def _synthetic(name: str) -> str:
    """Lee un fixture sintético en texto plano."""
    return (_FIXTURES / name).read_text(encoding="utf-8")


def _page(ld_blocks, head: str = "", title: str = "PcComponentes") -> str:
    """HTML 200 mínimo con los bloques JSON-LD indicados."""
    parts = [f"<html><head><title>{title}</title>{head}"]
    for block in ld_blocks:
        raw = block if isinstance(block, str) else json.dumps(block)
        parts.append(f'<script type="application/ld+json">{raw}</script>')
    parts.append("</head><body></body></html>")
    return "".join(parts)


def _offer(
    price: str | None = "249.00",
    availability: str | None = "https://schema.org/InStock",
    **extra,
) -> dict:
    """Oferta JSON-LD mínima."""
    offer: dict = {"@type": "Offer"}
    if price is not None:
        offer["price"] = price
    if availability is not None:
        offer["availability"] = availability
    offer.update(extra)
    return offer


def _product(offers, name: str | None = "Producto de prueba") -> dict:
    """Producto JSON-LD mínimo."""
    product: dict = {"@type": "product", "offers": offers}
    if name is not None:
        product["name"] = name
    return product


def test_store_identity() -> None:
    assert isinstance(STORE, PcComponentesStore)
    assert STORE.id == "pccomponentes"
    assert STORE.name == "PcComponentes"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.pccomponentes.com/roborock-q10vf",
        "https://pccomponentes.com/x",
        "http://www.pccomponentes.com/x",
        "https://WWW.PCCOMPONENTES.COM/x",
    ],
)
def test_matches_true(url: str) -> None:
    assert STORE.matches(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.amazon.es/dp/B0D8LHH8CX",
        "https://www.pccomponentes.pt/x",
        "ftp://www.pccomponentes.com/x",
    ],
)
def test_matches_false(url: str) -> None:
    assert not STORE.matches(url)


def test_canonical_url_normalizes() -> None:
    assert (
        STORE.canonical_url(
            "https://www.pccomponentes.com/Roborock-Q10VF?utm_source=x#top"
        )
        == "https://www.pccomponentes.com/roborock-q10vf"
    )
    assert (
        STORE.canonical_url("https://pccomponentes.com/roborock-q10vf/")
        == "https://www.pccomponentes.com/roborock-q10vf"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://www.pccomponentes.com/",
        "https://www.pccomponentes.com/categorias/portatiles",
        "https://www.pccomponentes.com/buscar?query=x",
        "https://www.pccomponentes.com/ofertas",
        "https://www.pccomponentes.com/marcas",
        "https://www.pccomponentes.com/login",
        "https://www.pccomponentes.com/cart",
        "https://www.pccomponentes.com/carrito",
        "https://www.amazon.es/dp/B0D8LHH8CX",
    ],
)
def test_canonical_url_unsupported(url: str) -> None:
    with pytest.raises(UnsupportedUrl):
        STORE.canonical_url(url)


def test_parse_product() -> None:
    snapshot = STORE.parse(200, _fixture("pccomponentes_producto"), _PRODUCT_URL)
    assert snapshot.title == (
        "Roborock Q10VF + Roborock Robot Aspirador Fregasuelos Con Autovaciado Negro"
    )
    assert snapshot.price_cents == 24900
    assert snapshot.available is True
    assert snapshot.image_url is not None
    assert snapshot.image_url.startswith("https://img.pccomponentes.com/")


def test_parse_cloudflare_status_403() -> None:
    with pytest.raises(Blocked):
        STORE.parse(403, _fixture("pccomponentes_cloudflare"), _PRODUCT_URL)


def test_parse_cloudflare_title_with_status_200() -> None:
    with pytest.raises(Blocked):
        STORE.parse(200, _fixture("pccomponentes_cloudflare"), _PRODUCT_URL)


@pytest.mark.parametrize("fragment", ["cf-chl", "challenge-platform/h/"])
def test_parse_cloudflare_by_marker_in_html(fragment: str) -> None:
    html = _page([], head=f"<!-- {fragment} -->")
    with pytest.raises(Blocked):
        STORE.parse(200, html, _URL)


def test_parse_amazon_captcha_marker_no_bloquea() -> None:
    """El marcador del captcha de Amazon no es un muro de PcComponentes."""
    html = _page([_product(_offer())], head="<!-- validateCaptcha -->")
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.price_cents == 24900


def test_parse_out_of_stock() -> None:
    snapshot = STORE.parse(200, _synthetic("pccomponentes_sin_stock.html"), _URL)
    assert snapshot.title == "Roborock Q10VF"
    assert snapshot.price_cents is None
    assert snapshot.available is False


def test_parse_weird_page() -> None:
    with pytest.raises(ParseError):
        STORE.parse(200, _synthetic("pccomponentes_raro.html"), _URL)


def test_parse_aggregate_without_own_offer_uses_lowprice() -> None:
    offers = {
        "@type": "AggregateOffer",
        "lowPrice": "159",
        "offers": [
            _offer(price="199.00", offeredBy={"@type": "Organization", "name": "Otro"})
        ],
    }
    html = _page([_product(offers)])
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.price_cents == 15900
    assert snapshot.available is True


@pytest.mark.parametrize("status", [404, 410])
def test_parse_not_found(status: int) -> None:
    with pytest.raises(ProductNotFound):
        STORE.parse(status, "<html></html>", _URL)


@pytest.mark.parametrize("status", [403, 429, 503, 500, 302])
def test_parse_blocked_status(status: int) -> None:
    with pytest.raises(Blocked):
        STORE.parse(status, "<html></html>", _URL)


def test_importing_package_registers_store() -> None:
    ids = [store.id for store in all_stores()]
    assert "amazon" in ids
    assert "pccomponentes" in ids
    assert find_store(_URL).id == "pccomponentes"


def test_offer_simple_dict_with_price() -> None:
    html = _page([_product(_offer(price="12.34"))])
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.price_cents == 1234
    assert snapshot.available is True


def test_aggregate_prefers_pccomponentes_offer() -> None:
    offers = {
        "@type": "AggregateOffer",
        "lowPrice": "159",
        "offers": [
            _offer(price="999.00", offeredBy={"name": "Otro"}),
            _offer(
                price="249.00",
                offeredBy={"@type": "Organization", "name": "PCCOMPONENTES"},
            ),
        ],
    }
    html = _page([_product(offers)])
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.price_cents == 24900
    assert snapshot.available is True


def test_aggregate_without_own_offer_uses_canonical_url() -> None:
    offers = {
        "@type": "AggregateOffer",
        "offers": [
            _offer(price="50.00"),
            _offer(
                price="75.5", url="https://www.pccomponentes.com/Roborock-Q10VF?x=1"
            ),
        ],
    }
    html = _page([_product(offers)])
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.price_cents == 7550


def test_direct_offers_list() -> None:
    offers = [
        _offer(price="10.00", offeredBy={"name": "Otro"}),
        _offer(price="20.00", offeredBy={"name": "PcComponentes"}),
    ]
    html = _page([_product(offers)])
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.price_cents == 2000


def test_aggregate_without_match_or_lowprice() -> None:
    offers = {
        "@type": "AggregateOffer",
        "offers": [_offer(price="50.00", offeredBy={"name": "Otro"})],
    }
    html = _page([_product(offers)])
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.price_cents is None
    assert snapshot.available is False


def test_invalid_jsonld_is_ignored() -> None:
    html = (
        "<html><head><title>PcComponentes</title>"
        '<script type="application/ld+json">no soy json</script>'
        f'<script type="application/ld+json">{json.dumps(_product(_offer()))}</script>'
        "</head><body></body></html>"
    )
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.price_cents == 24900


def test_product_inside_list() -> None:
    block = [{"@type": "BreadcrumbList"}, _product(_offer())]
    html = _page([block])
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.price_cents == 24900


def test_type_product_case_insensitive() -> None:
    product = _product(_offer())
    product["@type"] = "Product"
    html = _page([product])
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.price_cents == 24900


@pytest.mark.parametrize(
    "availability",
    ["https://schema.org/InStock", "https://schema.org/LimitedAvailability"],
)
def test_availability_available(availability: str) -> None:
    html = _page([_product(_offer(availability=availability))])
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.price_cents == 24900
    assert snapshot.available is True


@pytest.mark.parametrize(
    "availability",
    ["https://schema.org/OutOfStock", "https://schema.org/PreOrder", None],
)
def test_availability_unavailable(availability: str | None) -> None:
    html = _page([_product(_offer(availability=availability))])
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.price_cents is None
    assert snapshot.available is False


@pytest.mark.parametrize("price", [None, "gratis"])
def test_missing_or_invalid_price(price: str | None) -> None:
    html = _page([_product(_offer(price=price))])
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.price_cents is None
    assert snapshot.available is False


def test_title_uses_product_name() -> None:
    html = _page([_product(_offer(), name="Nombre del producto")])
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.title == "Nombre del producto"


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("Roborock Q10VF | PcComponentes.com", "Roborock Q10VF"),
        ("Roborock Q10VF", "Roborock Q10VF"),
    ],
)
def test_title_fallback_og_title(content: str, expected: str) -> None:
    head = f'<meta property="og:title" content="{content}">'
    html = _page([_product(_offer(), name=None)], head=head)
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.title == expected


def test_title_absent() -> None:
    html = _page([_product(_offer(), name=None)])
    with pytest.raises(ParseError):
        STORE.parse(200, html, _URL)


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("https://img.pccomponentes.com/a.jpg", "https://img.pccomponentes.com/a.jpg"),
        (
            ["https://img.pccomponentes.com/primera.jpg", "https://img/x.jpg"],
            "https://img.pccomponentes.com/primera.jpg",
        ),
        (
            {"url": "https://img.pccomponentes.com/dict.jpg"},
            "https://img.pccomponentes.com/dict.jpg",
        ),
    ],
)
def test_image_from_product(image, expected: str) -> None:
    product = _product(_offer())
    product["image"] = image
    html = _page([product])
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.image_url == expected


def test_image_fallback_og() -> None:
    head = '<meta property="og:image" content="https://img.pccomponentes.com/og.jpg">'
    html = _page([_product(_offer())], head=head)
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.image_url == "https://img.pccomponentes.com/og.jpg"


def test_image_absent() -> None:
    html = _page([_product(_offer())])
    snapshot = STORE.parse(200, html, _URL)
    assert snapshot.image_url is None


def test_request_for_devuelve_la_url_sin_extras() -> None:
    request = STORE.request_for(_URL)
    assert request.url == _URL
    assert request.headers == {}
    assert request.auth is None
