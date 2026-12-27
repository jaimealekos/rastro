"""Pruebas del módulo `photos` (versión grande de las fotos por tienda)."""

import pytest

from rastro.photos import large_photo_url


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://cloud10.todocoleccion.online/a/b_1.webp?size=292x292&crop=true",
            "https://cloud10.todocoleccion.online/a/b_1.jpg",
        ),
        (
            "https://cdn.wallapop.com/images/10420/lp/6m/__/i69.jpg?pictureSize=W640",
            "https://cdn.wallapop.com/images/10420/lp/6m/__/i69.jpg?pictureSize=W1024",
        ),
        (
            "https://m.media-amazon.com/images/I/41B._AC_SY300_QL70_ML2_.jpg",
            "https://m.media-amazon.com/images/I/41B.jpg",
        ),
        (
            "https://pictures.abebooks.com/images/I/41B._AC_SY300_QL70_ML2_.jpg",
            "https://pictures.abebooks.com/images/I/41B.jpg",
        ),
        (
            "https://assets.catawiki.com/image/cw_thumb2/plain/abc.jpg",
            "https://assets.catawiki.com/image/cw_large/plain/abc.jpg",
        ),
        (
            "https://www.delcampe.net/static/img_thumb/abc.jpg?w=100",
            "https://www.delcampe.net/static/img_large/abc.jpg?w=100",
        ),
        (
            "https://img.ma-shops.com/coinsnb/pic/644x600/g.jpg",
            "https://img.ma-shops.com/coinsnb/pic/g.jpg",
        ),
        (
            "https://images.milanuncios.com/api/v1/a.jpg",
            "https://images.milanuncios.com/api/v1/a.jpg?rule=hw1200",
        ),
        (
            "https://i.ebayimg.com/images/g/aaa/s-l500.jpg",
            "https://i.ebayimg.com/images/g/aaa/s-l1600.jpg",
        ),
    ],
)
def test_large_photo_url_por_tienda(url: str, expected: str) -> None:
    assert large_photo_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://cloud10.todocoleccion.online/a/b_1.jpg",
        "https://cdn.wallapop.com/images/i69.jpg?pictureSize=W1024",
        "https://m.media-amazon.com/images/I/41B.jpg",
        "https://pictures.abebooks.com/images/I/41B.jpg",
        "https://assets.catawiki.com/image/cw_large/plain/abc.jpg",
        "https://www.delcampe.net/static/img_large/abc.jpg?w=100",
        "https://img.ma-shops.com/coinsnb/pic/g.jpg",
        "https://images.milanuncios.com/api/v1/a.jpg?rule=hw1200",
        "https://i.ebayimg.com/images/g/aaa/s-l1600.jpg",
    ],
)
def test_large_photo_url_ya_grande_es_none(url: str) -> None:
    assert large_photo_url(url) is None


def test_large_photo_url_milanuncios_sustituye_rule() -> None:
    assert (
        large_photo_url("https://images.milanuncios.com/a.jpg?rule=hw545")
        == "https://images.milanuncios.com/a.jpg?rule=hw1200"
    )


def test_large_photo_url_host_desconocido_es_none() -> None:
    assert large_photo_url("https://example.com/a.jpg") is None


@pytest.mark.parametrize("url", [None, "", "   "])
def test_large_photo_url_vacia_es_none(url: str | None) -> None:
    assert large_photo_url(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "http://",
        "://sin-esquema/a.jpg",
        "https://cloud10.todocoleccion.online/a/sin_extension",
    ],
)
def test_large_photo_url_mal_formada_es_none(url: str) -> None:
    assert large_photo_url(url) is None


@pytest.mark.parametrize("url", ["http://[::1", "https://[::1"])
def test_large_photo_url_que_no_se_puede_analizar_se_devuelve_tal_cual(url: str) -> None:
    assert large_photo_url(url) == url
