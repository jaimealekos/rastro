"""Pruebas del módulo `todocoleccion` (tienda de búsqueda)."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from rastro.fetcher import _decode
from rastro.searches import get_source
from rastro.searches.base import SearchQuery
from rastro.searches.todocoleccion import (
    SOURCE,
    TodocoleccionSearch,
    large_image_url,
)
from rastro.stores.base import Blocked, ParseError

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "todocoleccion"
_FIXED = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
_URL = "https://www.todocoleccion.net/buscador?bu=%22tintin%22&O=r"


def _fixture(name: str) -> str:
    """Lee un fixture real y lo decodifica como el fetcher."""
    content = (_FIXTURES / f"{name}.html").read_bytes()
    return _decode(content, {"Content-Type": "text/html; charset=utf-8"})


def _url(query: SearchQuery, cursor: str | None = None) -> str:
    return SOURCE.request_for(query, cursor).url


def test_source_identity() -> None:
    assert isinstance(SOURCE, TodocoleccionSearch)
    assert SOURCE.id == "todocoleccion"
    assert SOURCE.name == "todocoleccion"


def test_registro_importa_la_tienda() -> None:
    assert get_source("todocoleccion") is SOURCE


def test_request_for_comillas_y_sin_filtros() -> None:
    url = _url(SearchQuery(text='"tintin"'))
    assert url == "https://www.todocoleccion.net/buscador?bu=%22tintin%22&O=r"


def test_request_for_orden_de_parametros() -> None:
    query = SearchQuery(
        text='"tintin en el tibet"',
        min_price_cents=500,
        max_price_cents=20000,
        category="coches-escala",
    )
    url = _url(query, cursor="3")
    assert url.index("bu=") < url.index("O=")
    assert url.index("O=") < url.index("preciodesde=5")
    assert url.index("preciodesde=5") < url.index("preciohasta=200")
    assert url.index("preciohasta=200") < url.index("sec=coches-escala")
    assert url.index("sec=coches-escala") < url.index("P=3")


def test_request_for_redondea_los_filtros() -> None:
    url = _url(SearchQuery(text="tintin", min_price_cents=550, max_price_cents=19950))
    assert "preciodesde=5&" in url
    assert url.endswith("preciohasta=200")


def test_web_url_es_la_pagina_del_buscador() -> None:
    query = SearchQuery(
        text='"tintin en el tibet"',
        min_price_cents=500,
        max_price_cents=20000,
        category="coches-escala",
    )
    assert SOURCE.web_url(query) == _url(query)


def test_parse_listado_comillas_precio() -> None:
    query = SearchQuery(
        text='"tintin en el tibet"', min_price_cents=500, max_price_cents=20000
    )
    page = SOURCE.parse(
        200, _fixture("buscador_recientes_comillas_precio"), _url(query), _FIXED
    )
    assert page.no_results is False
    assert page.next_cursor == "2"
    assert len(page.listings) == 30
    first = page.listings[0]
    assert first.listing_id == "711631435"
    assert first.numeric_id == 711631435
    assert first.title == (
        "coche tintin el taxi de nueva delhi tintin en el tibet nuevo caja sin abrir"
    )
    assert first.price_cents == 2500
    assert first.url == (
        "https://www.todocoleccion.net/coches-a-escala-1-43/"
        "coche-tintin-taxi-nueva-delhi-tintin-tibet-nuevo-caja-sin-abrir~x711631435"
    )
    assert first.image_url is not None
    assert first.seller is None
    assert first.listed_at is None
    assert first.is_auction is False


def test_parse_subasta_de_tarjeta() -> None:
    query = SearchQuery(text="tintin")
    page = SOURCE.parse(
        200, _fixture("buscador_recientes_p2"), _url(query, cursor="2"), _FIXED
    )
    assert page.next_cursor == "3"
    first = page.listings[0]
    assert first.listing_id == "335027243"
    assert first.price_cents == 518
    assert first.is_auction is True
    assert first.auction_ends_at == datetime(
        2026, 10, 18, 17, 10, tzinfo=timezone(timedelta(hours=2))
    )


@pytest.mark.parametrize(
    "name",
    ["buscador_sin_resultados", "buscador_comillas_sugerencias"],
)
def test_parse_sin_resultados(name: str) -> None:
    page = SOURCE.parse(
        200, _fixture(name), _url(SearchQuery(text='"tintin"')), _FIXED
    )
    assert page.no_results is True
    assert page.listings == ()
    assert page.next_cursor is None


@pytest.mark.parametrize("status", [403, 429, 503])
def test_parse_blocked(status: int) -> None:
    with pytest.raises(Blocked):
        SOURCE.parse(status, "<html></html>", _URL, _FIXED)


@pytest.mark.parametrize("status", [302, 500])
def test_parse_otro_estado_es_error(status: int) -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(status, "<html></html>", _URL, _FIXED)


def test_parse_basura_es_error_de_maqueta() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(200, "<html><body>nada</body></html>", _URL, _FIXED)


def _cards_page(ids: list[str]) -> str:
    cards = "".join(
        f'<div class="card-lote" data-testid="{card_id}">'
        f'<a id="lot-title-{card_id}" href="/lote-{card_id}~x{card_id}">Lote {card_id}</a>'
        f'<span class="card-price">10,00 €</span>'
        "</div>"
        for card_id in ids
    )
    return f"<html><body>{cards}</body></html>"


def test_parse_tarjeta_con_id_no_numerico_se_salta() -> None:
    page = SOURCE.parse(
        200, _cards_page(["abc", "123"]), _url(SearchQuery(text="tintin")), _FIXED
    )
    assert [listing.listing_id for listing in page.listings] == ["123"]
    assert page.listings[0].numeric_id == 123


def test_parse_sin_ninguna_tarjeta_valida_es_error() -> None:
    with pytest.raises(ParseError):
        SOURCE.parse(200, _cards_page(["abc"]), _url(SearchQuery(text="tintin")), _FIXED)


def test_large_image_url_webp_a_jpg_600() -> None:
    url = (
        "https://cloud10.todocoleccion.online/antiguedades/tc/2020/08/02/13/"
        "213466917.webp"
    )
    assert large_image_url(url) == (
        "https://cloud10.todocoleccion.online/antiguedades/tc/2020/08/02/13/"
        "213466917.jpg?size=600x600"
    )


def test_large_image_url_jpg_con_query() -> None:
    url = (
        "https://cloud10.todocoleccion.online/antiguedades/tc/2020/08/02/13/"
        "213466917.jpg?size=292x292&crop=true"
    )
    assert large_image_url(url) == (
        "https://cloud10.todocoleccion.online/antiguedades/tc/2020/08/02/13/"
        "213466917.jpg?size=600x600"
    )


def test_large_image_url_otro_host_intacta() -> None:
    url = "https://img.wallapop.com/foo.webp?size=292x292"
    assert large_image_url(url) == url


def test_large_image_url_sin_ruta_intacta() -> None:
    url = "https://cloud10.todocoleccion.online"
    assert large_image_url(url) == url
