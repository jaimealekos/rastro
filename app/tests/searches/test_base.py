"""Pruebas del módulo `busquedas_base`."""

from dataclasses import FrozenInstanceError
from datetime import datetime

import pytest

from rastro.fetchrequest import FetchRequest
from rastro.searches import all_sources, get_source, register
from rastro.searches.base import (
    Listing,
    SearchPage,
    SearchQuery,
    clean_page,
    normalize_title,
    parse_excluded_words,
    price_in_range,
    title_has_excluded,
)


class _FakeSource:
    """Tienda de búsqueda falsa para las pruebas del registro."""

    def __init__(self, source_id: str, name: str) -> None:
        self.id = source_id
        self.name = name

    def request_for(self, query: SearchQuery, cursor: str | None) -> FetchRequest:
        return FetchRequest("https://ejemplo.com")

    def parse(self, status: int, text: str, url: str, fetched_at: datetime) -> SearchPage:
        return SearchPage(listings=(), next_cursor=None, no_results=True)


def test_normalize_title() -> None:
    assert normalize_title("Tintín: ¡El LOTO azul!") == "tintin el loto azul"


def test_parse_excluded_words() -> None:
    assert parse_excluded_words("réplica, Reproducción  copia") == ("replica", "reproduccion", "copia")
    assert parse_excluded_words("") == ()
    assert parse_excluded_words("copia,,copia  ") == ("copia",)


def test_parse_excluded_words_con_guion() -> None:
    assert parse_excluded_words("copia-barata") == ("copia", "barata")
    assert title_has_excluded("Reloj copia-barata", parse_excluded_words("copia-barata")) is True


def test_title_has_excluded_whole_word() -> None:
    assert title_has_excluded("Copiadora industrial", ["copia"]) is False
    assert title_has_excluded("Réplica del reloj", ["replica"]) is True
    assert title_has_excluded("Reloj original", ["replica"]) is False


def test_price_in_range() -> None:
    query = SearchQuery(text="reloj", min_price_cents=1000, max_price_cents=5000)
    assert price_in_range(None, query) is True
    assert price_in_range(1000, query) is True
    assert price_in_range(5000, query) is True
    assert price_in_range(999, query) is False
    assert price_in_range(5001, query) is False


def test_price_in_range_only_min() -> None:
    query = SearchQuery(text="reloj", min_price_cents=1000)
    assert price_in_range(1000, query) is True
    assert price_in_range(999, query) is False
    assert price_in_range(999999, query) is True


def test_price_in_range_only_max() -> None:
    query = SearchQuery(text="reloj", max_price_cents=5000)
    assert price_in_range(5000, query) is True
    assert price_in_range(5001, query) is False
    assert price_in_range(0, query) is True


def test_register_duplicate_id() -> None:
    register(_FakeSource("prueba-base-duplicada", "Prueba"))
    with pytest.raises(ValueError, match="Tienda de búsqueda repetida"):
        register(_FakeSource("prueba-base-duplicada", "Otra"))


def test_all_sources_returns_copy() -> None:
    source = _FakeSource("prueba-base-copia", "Prueba")
    register(source)
    copy = all_sources()
    copy.clear()
    assert source in all_sources()


def test_get_source_unknown() -> None:
    with pytest.raises(KeyError, match="Tienda de búsqueda desconocida"):
        get_source("tienda-que-no-existe")


def test_get_source_found() -> None:
    source = _FakeSource("prueba-base-encontrada", "Prueba")
    register(source)
    assert get_source("prueba-base-encontrada") is source


def test_fetch_request_defaults_and_immutability() -> None:
    request = FetchRequest("https://ejemplo.com")
    assert request.headers == {}
    assert request.auth is None
    with pytest.raises(FrozenInstanceError):
        request.auth = "ebay"


def test_listing_is_immutable() -> None:
    listing = Listing(
        listing_id="706066545",
        title="Reloj",
        url="https://www.todocoleccion.net/x",
        price_cents=1000,
        image_url=None,
        seller=None,
        is_auction=False,
        auction_ends_at=None,
        listed_at=None,
        numeric_id=706066545,
    )
    assert listing.numeric_id == 706066545
    with pytest.raises(FrozenInstanceError):
        listing.title = "Otro"


def _listing(**changes: object) -> Listing:
    """Listing válido con los campos cambiados que se indiquen."""
    fields: dict[str, object] = {
        "listing_id": "1",
        "title": "Reloj",
        "url": "https://ejemplo.es/anuncio/1",
        "price_cents": 1000,
        "image_url": "https://ejemplo.es/imagen.jpg",
        "seller": "vendedor",
        "is_auction": False,
        "auction_ends_at": None,
        "listed_at": None,
        "numeric_id": 1,
    }
    fields.update(changes)
    return Listing(**fields)


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "ftp://ejemplo.es/anuncio",
        "https:///sin-host",
        "/relativa",
        "https://[x",
    ],
)
def test_clean_page_quita_anuncios_con_url_no_http(url: str) -> None:
    page = SearchPage(
        listings=(
            _listing(url=url),
            _listing(listing_id="2", url="http://ejemplo.es/anuncio/2"),
        ),
        next_cursor=None,
        no_results=False,
    )
    cleaned = clean_page(page)
    assert [listing.listing_id for listing in cleaned.listings] == ["2"]


def test_clean_page_imagen_no_http_a_none() -> None:
    page = SearchPage(
        listings=(
            _listing(image_url="https://[x"),
            _listing(listing_id="2", image_url="ftp://ejemplo.es/i.jpg"),
            _listing(listing_id="3", image_url="https://ejemplo.es/i.jpg"),
            _listing(listing_id="4", image_url=None),
        ),
        next_cursor=None,
        no_results=False,
    )
    cleaned = clean_page(page)
    assert [listing.image_url for listing in cleaned.listings] == [
        None,
        None,
        "https://ejemplo.es/i.jpg",
        None,
    ]


def test_clean_page_surrogates_a_ufffd() -> None:
    page = SearchPage(
        listings=(
            _listing(
                title="Tit\ud800lo",
                seller="vend\udfff",
                image_url="https://ejemplo.es/i.jpg",
            ),
        ),
        next_cursor=None,
        no_results=False,
    )
    cleaned = clean_page(page)
    listing = cleaned.listings[0]
    assert listing.title == "Tit\ufffdlo"
    assert listing.seller == "vend\ufffd"


@pytest.mark.parametrize(
    ("numeric_id", "expected"),
    [
        (None, None),
        (0, 0),
        (2**63 - 1, 2**63 - 1),
        (-(2**63), -(2**63)),
        (2**63, None),
        (-(2**63) - 1, None),
    ],
)
def test_clean_page_numeric_id_fuera_de_int64(
    numeric_id: int | None, expected: int | None
) -> None:
    page = SearchPage(
        listings=(_listing(numeric_id=numeric_id),),
        next_cursor=None,
        no_results=False,
    )
    assert clean_page(page).listings[0].numeric_id == expected
