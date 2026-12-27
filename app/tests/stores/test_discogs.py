"""Pruebas del módulo `discogs` (tienda de precio por la API oficial).

Los JSON de prueba son inventados y mínimos: no hay muestra real de la API.
"""

import json

import pytest

from rastro.stores import all_stores, find_store
from rastro.stores.base import (
    Blocked,
    ParseError,
    ProductNotFound,
    UnsupportedUrl,
)
from rastro.stores.discogs import STORE, DiscogsStore

_URL = "https://www.discogs.com/release/12345"
_API_URL = "https://api.discogs.com/releases/12345?curr_abbr=EUR"


def _release() -> dict:
    """Liberación inventada, mínima, con los campos que lee la tienda."""
    return {
        "title": "El Jinete",
        "artists_sort": "Iron Maiden",
        "lowest_price": 12.5,
        "num_for_sale": 3,
        "images": [
            {
                "uri150": "https://img.discogs.com/portada-150.jpg",
                "uri": "https://img.discogs.com/portada.jpg",
                "thumb": "https://img.discogs.com/portada-thumb.jpg",
            }
        ],
    }


def _text(**changes) -> str:
    """JSON de la liberación con campos cambiados."""
    data = _release()
    data.update(changes)
    return json.dumps(data)


def _without(key: str) -> str:
    """JSON de la liberación sin un campo."""
    data = _release()
    del data[key]
    return json.dumps(data)


def test_store_identity() -> None:
    assert isinstance(STORE, DiscogsStore)
    assert STORE.id == "discogs"
    assert STORE.name == "Discogs"


def test_importing_module_registers_store() -> None:
    assert "discogs" in [store.id for store in all_stores()]
    assert find_store(_URL).id == "discogs"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.discogs.com/release/12345",
        "https://discogs.com/release/12345",
        "https://www.discogs.com/release/12345-artista-titulo",
        "https://www.discogs.com/es/release/12345-artista-titulo",
        "https://www.discogs.com/release/12345/",
        "https://www.discogs.com/release/12345?utm_source=x#top",
    ],
)
def test_matches_true(url: str) -> None:
    assert STORE.matches(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.discogs.com/",
        "https://www.discogs.com/artist/12345",
        "https://www.discogs.com/release/",
        "https://www.discogs.com/release/abc",
        "https://www.discogs.com/release/12345/extra",
        "https://www.discogs.com/marketplace/release/12345",
        "https://example.com/release/12345",
    ],
)
def test_matches_false(url: str) -> None:
    assert not STORE.matches(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://discogs.com/es/release/12345-artista-titulo?x=1#y",
        "https://www.discogs.com/release/12345/",
        "https://www.discogs.com/pt_BR/release/12345",
    ],
)
def test_canonical_url_normalizes(url: str) -> None:
    assert STORE.canonical_url(url) == _URL


def test_canonical_url_unsupported() -> None:
    with pytest.raises(UnsupportedUrl):
        STORE.canonical_url("https://www.discogs.com/artist/12345")


def test_request_for_usa_la_api_con_euros_y_auth() -> None:
    request = STORE.request_for(_URL)
    assert request.url == _API_URL
    assert request.headers == {}
    assert request.auth == "discogs"


def test_request_for_con_slug() -> None:
    request = STORE.request_for(
        "https://www.discogs.com/es/release/12345-artista-titulo?x=1"
    )
    assert request.url == _API_URL


def test_request_for_unsupported() -> None:
    with pytest.raises(UnsupportedUrl):
        STORE.request_for("https://www.discogs.com/release/sin-numero")


def test_parse_ficha() -> None:
    snapshot = STORE.parse(200, _text(), _URL)
    assert snapshot.title == "Iron Maiden – El Jinete"
    assert snapshot.price_cents == 1250
    assert snapshot.available is True
    assert snapshot.image_url == "https://img.discogs.com/portada-150.jpg"
    assert snapshot.auction_ends_at is None
    assert snapshot.seller is None


def test_parse_imagen_usa_uri_si_no_hay_uri150() -> None:
    data = _release()
    del data["images"][0]["uri150"]
    snapshot = STORE.parse(200, json.dumps(data), _URL)
    assert snapshot.image_url == "https://img.discogs.com/portada.jpg"


def test_parse_imagen_usa_thumb_si_no_hay_uri() -> None:
    data = _release()
    del data["images"][0]["uri150"]
    del data["images"][0]["uri"]
    snapshot = STORE.parse(200, json.dumps(data), _URL)
    assert snapshot.image_url == "https://img.discogs.com/portada-thumb.jpg"


def test_parse_imagen_relativa_es_absoluta() -> None:
    snapshot = STORE.parse(
        200, _text(images=[{"uri150": "//img.discogs.com/relativa.jpg"}]), _URL
    )
    assert snapshot.image_url == "https://img.discogs.com/relativa.jpg"


def test_parse_sin_imagenes() -> None:
    assert STORE.parse(200, _text(images=[]), _URL).image_url is None
    assert STORE.parse(200, _without("images"), _URL).image_url is None


def test_parse_titulo_colapsa_espacios_y_resuelve_entidades() -> None:
    snapshot = STORE.parse(
        200,
        _text(title="  Rock   &amp;  Roll  ", artists_sort="  Los  Bravos "),
        _URL,
    )
    assert snapshot.title == "Los Bravos – Rock & Roll"


def test_parse_sin_precio_no_disponible() -> None:
    snapshot = STORE.parse(200, _without("lowest_price"), _URL)
    assert snapshot.available is False
    assert snapshot.price_cents is None


def test_parse_precio_no_entendido_no_disponible() -> None:
    snapshot = STORE.parse(200, _text(lowest_price="desconocido"), _URL)
    assert snapshot.available is False
    assert snapshot.price_cents is None


def test_parse_precio_cero_no_es_precio() -> None:
    snapshot = STORE.parse(200, _text(lowest_price=0), _URL)
    assert snapshot.available is False
    assert snapshot.price_cents is None


def test_parse_sin_unidades_no_disponible_y_sin_precio() -> None:
    snapshot = STORE.parse(200, _text(num_for_sale=0), _URL)
    assert snapshot.available is False
    assert snapshot.price_cents is None


def test_parse_sin_num_for_sale_es_error() -> None:
    with pytest.raises(ParseError, match="copias"):
        STORE.parse(200, _without("num_for_sale"), _URL)


def test_parse_reto_antibots_con_200_es_bloqueo() -> None:
    with pytest.raises(Blocked):
        STORE.parse(200, "<title>Just a moment...</title>", _URL)


def test_parse_401_pide_revisar_el_token() -> None:
    with pytest.raises(ParseError, match="revisa el token en Ajustes") as error:
        STORE.parse(401, "{}", _URL)
    assert "Discogs" in str(error.value)
    assert _URL in str(error.value)


@pytest.mark.parametrize("status", [404, 410])
def test_parse_not_found(status: int) -> None:
    with pytest.raises(ProductNotFound):
        STORE.parse(status, "{}", _URL)


@pytest.mark.parametrize("status", [403, 429, 503])
def test_parse_blocked_status(status: int) -> None:
    with pytest.raises(Blocked):
        STORE.parse(status, "{}", _URL)


@pytest.mark.parametrize("status", [400, 500])
def test_parse_otro_estado_es_error(status: int) -> None:
    with pytest.raises(ParseError, match="Discogs") as error:
        STORE.parse(status, "{}", _URL)
    assert _URL in str(error.value)


def test_parse_json_roto_es_error_con_tienda_y_url() -> None:
    with pytest.raises(ParseError) as error:
        STORE.parse(200, "{no es json", _URL)
    assert "Discogs" in str(error.value)
    assert _URL in str(error.value)


def test_parse_json_que_no_es_objeto_es_error() -> None:
    with pytest.raises(ParseError, match="Discogs"):
        STORE.parse(200, "[]", _URL)


@pytest.mark.parametrize("key", ["title", "artists_sort"])
def test_parse_sin_titulo_o_artista_es_error_con_tienda_y_url(key: str) -> None:
    with pytest.raises(ParseError) as error:
        STORE.parse(200, _without(key), _URL)
    assert "Discogs" in str(error.value)
    assert _URL in str(error.value)
