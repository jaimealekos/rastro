"""Pruebas de las utilidades comunes JSON-LD de las tiendas."""

import json

import pytest
from selectolax.parser import HTMLParser

from rastro.stores.base import Blocked, ParseError, ProductNotFound
from rastro.stores.jsonld import (
    OfferData,
    absolute_url,
    check_status,
    extract_offer,
    find_object,
    first_offer,
    has_type,
    iter_ld_objects,
    plain_text,
)

_URL = "https://www.ejemplo.es/producto"


def _page(*blocks: object) -> HTMLParser:
    """Árbol HTML con los bloques JSON-LD indicados (texto o estructura)."""
    parts = ["<html><head>"]
    for block in blocks:
        raw = block if isinstance(block, str) else json.dumps(block)
        parts.append(f'<script type="application/ld+json">{raw}</script>')
    parts.append("</head><body></body></html>")
    return HTMLParser("".join(parts))


def test_iter_ld_objects_listas_graph_y_rotos() -> None:
    tree = _page(
        "{no es json",
        [{"@id": "a"}, "texto", {"@id": "b"}],
        {"@context": "https://schema.org", "@graph": [{"@id": "g1"}, {"@id": "g2"}]},
        {"@id": "d"},
    )
    ids = [
        obj.get("@id")
        for obj in iter_ld_objects(tree)
        if isinstance(obj.get("@id"), str)
    ]
    assert ids == ["a", "b", "g1", "g2", "d"]


def test_iter_ld_objects_vacio_si_no_hay_bloques() -> None:
    assert list(iter_ld_objects(HTMLParser("<html></html>"))) == []


def test_has_type_texto_y_lista_sin_mayusculas() -> None:
    assert has_type({"@type": "Product"}, "product")
    assert has_type({"@type": ["Book", "Product"]}, "Product")
    assert not has_type({"@type": ["Book"]}, "Product")
    assert not has_type({}, "Product")


def test_find_object_y_clave_requerida() -> None:
    tree = _page(
        {"@type": "Product", "name": "sin oferta"},
        {"@type": "Product", "name": "con oferta", "offers": {}},
    )
    assert find_object(tree, "Product")["name"] == "sin oferta"
    assert find_object(tree, "Product", key="offers")["name"] == "con oferta"


def test_first_offer_dict_lista_y_vacio() -> None:
    assert first_offer({"price": 1}) == {"price": 1}
    assert first_offer(["no", {"price": 2}]) == {"price": 2}
    assert first_offer([]) is None
    assert first_offer(None) is None


def test_plain_text_entidades_y_espacios() -> None:
    assert plain_text("  Epson &amp;\n\t Epson  ") == "Epson & Epson"
    assert plain_text(None) == ""
    assert plain_text(12) == ""


@pytest.mark.parametrize(
    ("offer", "expected"),
    [
        (
            {
                "price": "24.60",
                "priceCurrency": "EUR",
                "availability": "https://schema.org/InStock",
            },
            OfferData(2460, True, "EUR", None),
        ),
        (
            {
                "Price": "24.60",
                "priceCurrency": "EUR",
                "availability": "http://schema.org/InStock",
            },
            OfferData(2460, True, "EUR", None),
        ),
        (
            {
                "price": 54.9,
                "priceCurrency": "EUR",
                "availability": "http://schema.org/LimitedAvailability",
            },
            OfferData(5490, True, "EUR", None),
        ),
        (
            {
                "price": 28.13,
                "priceCurrency": "EUR",
                "availability": "https://schema.org/OnlineOnly",
            },
            OfferData(2813, True, "EUR", None),
        ),
        (
            {
                "price": "10.00",
                "priceCurrency": "EUR",
                "availability": "https://schema.org/OutOfStock",
            },
            OfferData(None, False, "EUR", None),
        ),
        (
            {
                "price": "10.00",
                "priceCurrency": "EUR",
                "availability": "InStock",
            },
            OfferData(None, False, "EUR", None),
        ),
        (
            {
                "price": "10.00",
                "priceCurrency": "EUR",
                "availability": "ftp://schema.org/InStock",
            },
            OfferData(None, False, "EUR", None),
        ),
        (
            {"price": "10.00", "priceCurrency": "EUR"},
            OfferData(None, False, "EUR", None),
        ),
        (
            {
                "priceCurrency": "EUR",
                "availability": "https://schema.org/InStock",
            },
            OfferData(None, False, "EUR", None),
        ),
        (
            {
                "price": 10,
                "priceCurrency": "USD",
                "availability": "https://schema.org/InStock",
            },
            OfferData(None, False, "USD", None),
        ),
        (
            {
                "price": 10,
                "availability": "https://schema.org/InStock",
            },
            OfferData(None, False, None, None),
        ),
        (
            {
                "price": "no es número",
                "priceCurrency": "EUR",
                "availability": "https://schema.org/InStock",
            },
            OfferData(None, False, "EUR", None),
        ),
        (
            {
                "priceCurrency": "EUR",
                "availability": "https://schema.org/InStock",
                "priceSpecification": {
                    "@type": "UnitPriceSpecification",
                    "priceType": "https://schema.org/StrikethroughPrice",
                    "price": 99.9,
                },
                "addOn": [{"@type": "Offer", "price": 5, "priceCurrency": "EUR"}],
            },
            OfferData(None, False, "EUR", None),
        ),
        (
            {
                "price": " 10.50 ",
                "priceCurrency": "EUR",
                "availability": "https://schema.org/InStock",
            },
            OfferData(1050, True, "EUR", None),
        ),
    ],
)
def test_extract_offer(offer: dict, expected: OfferData) -> None:
    assert extract_offer(offer) == expected


def test_extract_offer_vendedor_y_sin_oferta() -> None:
    base = {
        "price": "10.00",
        "priceCurrency": "EUR",
        "availability": "https://schema.org/InStock",
    }
    con_nombre = extract_offer({**base, "seller": {"name": " Home-set "}})
    assert con_nombre.seller == "Home-set"
    con_texto = extract_offer({**base, "seller": "Tienda &amp; Cía"})
    assert con_texto.seller == "Tienda & Cía"
    assert extract_offer({**base, "seller": {"name": ""}}).seller is None
    assert extract_offer({**base, "seller": None}).seller is None
    assert extract_offer(None) == OfferData(None, False, None, None)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://cdn.ejemplo.es/a.jpg", "https://cdn.ejemplo.es/a.jpg"),
        ("/img/a.jpg", "https://www.ejemplo.es/img/a.jpg"),
        ("//cdn.ejemplo.es/a.jpg", "https://cdn.ejemplo.es/a.jpg"),
        (["", "https://cdn.ejemplo.es/b.jpg"], "https://cdn.ejemplo.es/b.jpg"),
        (
            {"contentUrl": "https://cdn.ejemplo.es/c.jpg", "url": "https://x/d.jpg"},
            "https://cdn.ejemplo.es/c.jpg",
        ),
        ({"thumbnailUrl": "/img/t.jpg"}, "https://www.ejemplo.es/img/t.jpg"),
        (None, None),
        ([], None),
    ],
)
def test_absolute_url(raw: object, expected: str | None) -> None:
    assert absolute_url(_URL, raw) == expected


@pytest.mark.parametrize("status", [403, 429, 503])
def test_check_status_blocked(status: int) -> None:
    with pytest.raises(Blocked):
        check_status("Tienda", status, "<html></html>", _URL)


def test_check_status_muro_anti_bots() -> None:
    with pytest.raises(Blocked):
        check_status("Tienda", 200, "<!-- cf-chl -->", _URL)


@pytest.mark.parametrize("status", [404, 410])
def test_check_status_not_found(status: int) -> None:
    with pytest.raises(ProductNotFound):
        check_status("Tienda", status, "<html></html>", _URL)


@pytest.mark.parametrize("status", [500, 302, 400])
def test_check_status_otro_estado(status: int) -> None:
    with pytest.raises(ParseError):
        check_status("Tienda", status, "<html></html>", _URL)


def test_check_status_ok() -> None:
    check_status("Tienda", 200, "<html></html>", _URL)
