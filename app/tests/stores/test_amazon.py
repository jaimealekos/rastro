"""Pruebas del módulo `amazon`."""

import gzip
from pathlib import Path

import pytest

from rastro.stores import find_store
from rastro.stores.amazon import STORE, AmazonStore
from rastro.stores.base import (
    Blocked,
    ParseError,
    ProductNotFound,
    UnsupportedUrl,
)

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _fixture(name: str) -> str:
    """Lee un fixture real comprimido con gzip."""
    with gzip.open(_FIXTURES / f"{name}.html.gz") as handle:
        return handle.read().decode("utf-8")


def _synthetic(name: str) -> str:
    """Lee un fixture sintético en texto plano."""
    return (_FIXTURES / name).read_text(encoding="utf-8")


def _minimal(body: str = "", title: str = "Producto de prueba") -> str:
    """HTML 200 mínimo con título de producto reconocible."""
    return (
        "<html><head><title>Amazon.es</title></head><body>"
        f'<span id="productTitle">{title}</span>{body}'
        "</body></html>"
    )


def test_store_identity() -> None:
    assert isinstance(STORE, AmazonStore)
    assert STORE.id == "amazon"
    assert STORE.name == "Amazon.es"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.amazon.es/dp/B0D8LHH8CX",
        "http://amazon.es/x",
        "https://WWW.AMAZON.ES/dp/B0D8LHH8CX",
    ],
)
def test_matches_true(url: str) -> None:
    assert STORE.matches(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.amazon.com/dp/B0D8LHH8CX",
        "https://amzn.eu/d/abc",
        "https://www.pccomponentes.com/x",
        "ftp://www.amazon.es/dp/B0D8LHH8CX",
    ],
)
def test_matches_false(url: str) -> None:
    assert not STORE.matches(url)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://www.amazon.es/Google-Pixel-Buds-Pro-2/dp/B0D8LHH8CX"
            "/ref=sr_1_1?keywords=x&th=1",
            "https://www.amazon.es/dp/B0D8LHH8CX",
        ),
        (
            "https://www.amazon.es/gp/product/b0d8lhh8cx",
            "https://www.amazon.es/dp/B0D8LHH8CX",
        ),
        (
            "https://www.amazon.es/gp/aw/d/B0D8LHH8CX",
            "https://www.amazon.es/dp/B0D8LHH8CX",
        ),
        (
            "https://www.amazon.es/exec/obidos/ASIN/B0D8LHH8CX",
            "https://www.amazon.es/dp/B0D8LHH8CX",
        ),
    ],
)
def test_canonical_url(url: str, expected: str) -> None:
    assert STORE.canonical_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://www.amazon.es/s?k=auriculares",
        "https://www.amazon.com/dp/B0D8LHH8CX",
        "https://www.amazon.es/dp/B0D8LHH8CXYZ",
    ],
)
def test_canonical_url_unsupported(url: str) -> None:
    with pytest.raises(UnsupportedUrl):
        STORE.canonical_url(url)


def test_parse_producto() -> None:
    snapshot = STORE.parse(
        200, _fixture("amazon_producto"), "https://www.amazon.es/dp/B0D8LHH8CX"
    )
    assert snapshot.title.startswith(
        "Google Pixel Buds Pro 2 - Auriculares de botón inalámbricos"
    )
    assert snapshot.price_cents == 22793
    assert snapshot.available is True
    assert (
        snapshot.image_url
        == "https://m.media-amazon.com/images/I/61ypAfESX5L._AC_SL1500_.jpg"
    )


def test_parse_sin_buybox() -> None:
    snapshot = STORE.parse(
        200, _fixture("amazon_sin_buybox"), "https://www.amazon.es/dp/B0D8LHH8CX"
    )
    assert snapshot.title.startswith("Écouteurs Sans Fil Apple AirPods Pro 2")
    assert snapshot.price_cents is None
    assert snapshot.available is False
    assert snapshot.image_url is not None
    assert snapshot.image_url.endswith("61SUj2aKoEL._AC_SL1500_.jpg")


def test_parse_producto_sin_twister() -> None:
    html = _fixture("amazon_producto").replace(
        "twister-plus-price-data-price", "twister-plus-price-data-price-off"
    )
    snapshot = STORE.parse(200, html, "https://www.amazon.es/dp/B0D8LHH8CX")
    assert snapshot.price_cents == 22793
    assert snapshot.available is True


def test_parse_captcha() -> None:
    with pytest.raises(Blocked):
        STORE.parse(200, _synthetic("amazon_captcha.html"), "https://www.amazon.es/dp/X000000000")


def test_parse_captcha_por_texto_sin_form() -> None:
    html = _minimal("<p>Introduce los caracteres que aparecen a continuación</p>")
    with pytest.raises(Blocked):
        STORE.parse(200, html, "https://www.amazon.es/dp/X000000000")


def test_parse_cloudflare_marker_no_bloquea() -> None:
    """El marcador del reto de Cloudflare no es el captcha de Amazon."""
    html = _minimal("<p>cf-chl challenge-platform/h/</p>")
    snapshot = STORE.parse(200, html, "https://www.amazon.es/dp/X000000000")
    assert snapshot.title == "Producto de prueba"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            '<div id="corePrice_feature_div"><span class="a-offscreen">227,93 €</span></div>',
            22793,
        ),
        (
            '<div id="corePriceDisplay_desktop_feature_div">'
            '<span class="priceToPay">19,99 €</span></div>',
            1999,
        ),
        ('<div id="corePrice_desktop">12,34 €</div>', 1234),
    ],
)
def test_parse_cada_selector_de_precio(body: str, expected: int) -> None:
    snapshot = STORE.parse(200, _minimal(body), "https://www.amazon.es/dp/X000000000")
    assert snapshot.price_cents == expected
    assert snapshot.available is True


def test_parse_out_of_stock_fuerza_precio_none() -> None:
    body = (
        '<span id="outOfStock"></span>'
        '<div id="corePrice_feature_div"><span class="a-offscreen">227,93 €</span></div>'
    )
    snapshot = STORE.parse(200, _minimal(body), "https://www.amazon.es/dp/X000000000")
    assert snapshot.price_cents is None
    assert snapshot.available is False


def test_parse_twister_invalido_pasa_al_siguiente() -> None:
    body = (
        '<span id="twister-plus-price-data-price" value="gratis"></span>'
        '<div id="corePrice_feature_div"><span class="a-offscreen">227,93 €</span></div>'
    )
    snapshot = STORE.parse(200, _minimal(body), "https://www.amazon.es/dp/X000000000")
    assert snapshot.price_cents == 22793


def test_parse_twister_primer_nodo_vacio_seguido_de_valido() -> None:
    body = (
        '<span id="twister-plus-price-data-price"></span>'
        '<span id="twister-plus-price-data-price" value="19.99"></span>'
    )
    snapshot = STORE.parse(200, _minimal(body), "https://www.amazon.es/dp/X000000000")
    assert snapshot.price_cents == 1999


def test_parse_a_offscreen_primer_nodo_vacio_seguido_de_valido() -> None:
    body = (
        '<div id="corePrice_feature_div">'
        '<span class="a-offscreen"></span>'
        '<span class="a-offscreen">227,93 €</span>'
        "</div>"
    )
    snapshot = STORE.parse(200, _minimal(body), "https://www.amazon.es/dp/X000000000")
    assert snapshot.price_cents == 22793


def test_parse_precio_eur_invalido_pasa_al_siguiente() -> None:
    body = (
        '<div id="corePrice_feature_div"><span class="a-offscreen">IVA incluido</span></div>'
        '<div id="corePriceDisplay_desktop_feature_div">'
        '<span class="priceToPay">19,99 €</span></div>'
    )
    snapshot = STORE.parse(200, _minimal(body), "https://www.amazon.es/dp/X000000000")
    assert snapshot.price_cents == 1999


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            '<img id="landingImage" data-old-hires="" src="https://img/foo.jpg">',
            "https://img/foo.jpg",
        ),
        (
            '<img id="landingImage" data-old-hires="   " src="https://img/foo.jpg">',
            "https://img/foo.jpg",
        ),
        ('<img id="landingImage" src="https://img/foo.jpg">', "https://img/foo.jpg"),
        ("", None),
    ],
)
def test_parse_imagen(body: str, expected: str | None) -> None:
    snapshot = STORE.parse(200, _minimal(body), "https://www.amazon.es/dp/X000000000")
    assert snapshot.image_url == expected


def test_parse_titulo_colapsa_espacios() -> None:
    html = _minimal(title="  Google   Pixel\n  Buds   Pro 2 ")
    snapshot = STORE.parse(200, html, "https://www.amazon.es/dp/X000000000")
    assert snapshot.title == "Google Pixel Buds Pro 2"


@pytest.mark.parametrize("status", [403, 429, 503, 500, 302])
def test_parse_blocked_status(status: int) -> None:
    with pytest.raises(Blocked):
        STORE.parse(status, "<html></html>", "https://www.amazon.es/dp/X000000000")


@pytest.mark.parametrize("status", [404, 410])
def test_parse_not_found_status(status: int) -> None:
    with pytest.raises(ProductNotFound):
        STORE.parse(status, "<html></html>", "https://www.amazon.es/dp/X000000000")


def test_parse_raro() -> None:
    with pytest.raises(ParseError):
        STORE.parse(200, _synthetic("amazon_raro.html"), "https://www.amazon.es/dp/X000000000")


def test_importing_package_registers_store() -> None:
    assert find_store("https://www.amazon.es/dp/B0D8LHH8CX").id == "amazon"


def test_request_for_devuelve_la_url_sin_extras() -> None:
    request = STORE.request_for("https://www.amazon.es/dp/B0D8LHH8CX")
    assert request.url == "https://www.amazon.es/dp/B0D8LHH8CX"
    assert request.headers == {}
    assert request.auth is None
