"""Pruebas de la composición de los correos de resultados de búsquedas."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from rastro.db import Search, SearchResult
from rastro.searchmail import compose_empty_alert, compose_results

TZ = ZoneInfo("Europe/Madrid")
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
_IMAGE_URL = (
    "https://cloud10.todocoleccion.online/antiguedades/tc/2020/08/02/13/"
    "213466917.webp"
)
_IMAGE_LARGE = (
    "https://cloud10.todocoleccion.online/antiguedades/tc/2020/08/02/13/"
    "213466917.jpg?size=600x600"
)


def _search(
    search_id: int = 1,
    text: str = "tintin",
    source_id: str = "todocoleccion",
) -> Search:
    return Search(
        id=search_id,
        source_id=source_id,
        query_text=text,
        min_price_cents=None,
        max_price_cents=None,
        category=None,
        excluded_words="",
        refresh_hours=None,
        active=True,
        baseline_at=NOW,
        baseline_max_numeric_id=None,
        had_results=True,
        empty_streak=0,
        empty_alert_sent=False,
        last_checked_at=NOW,
        last_error=None,
        next_check_at=NOW,
        created_at=NOW,
    )


def _result(
    result_id: int = 1,
    *,
    search_id: int = 1,
    title: str = "Tintín en el Tíbet",
    url: str = "https://x/1",
    price_cents: int | None = 10000,
    image_url: str | None = "https://img/1.jpg",
    is_auction: bool = False,
    auction_ends_at: datetime | None = None,
    relist_of: int | None = None,
    reappeared: bool = False,
) -> SearchResult:
    return SearchResult(
        id=result_id,
        search_id=search_id,
        listing_id=str(result_id),
        title=title,
        url=url,
        price_cents=price_cents,
        image_url=image_url,
        seller=None,
        is_auction=is_auction,
        auction_ends_at=auction_ends_at,
        listed_at=None,
        numeric_id=None,
        first_seen_at=NOW,
        in_baseline=False,
        relist_of=relist_of,
        reappeared=reappeared,
        filtered=False,
        notified_at=None,
        seen_at=None,
    )


_EMPTY_CELL = '<td width="288" style="width:48%;font-size:0;line-height:0;">'
_CARD_CELL = '<td width="288" valign="top" class="x-card"'


def _html_of(groups: list[tuple[Search, str, list[SearchResult]]]) -> str:
    return compose_results(groups, TZ)[2]


def test_asunto_singular() -> None:
    groups = [(_search(), "todocoleccion", [_result(1), _result(2)])]

    subject, _, _ = compose_results(groups, TZ)

    assert subject == "Rastro: 2 nuevos en «tintin» (todocoleccion)"


def test_asunto_plural() -> None:
    groups = [
        (_search(1), "todocoleccion", [_result(1)]),
        (_search(2, "omega"), "Wallapop", [_result(2), _result(3)]),
    ]

    subject, _, _ = compose_results(groups, TZ)

    assert subject == "Rastro: 3 nuevos en 2 búsquedas"


def test_html_escapa_el_titulo_y_la_url() -> None:
    result = _result(title='<b>"Oferta"</b>', url="https://x/1?a=1&b=2")

    _, _, html = compose_results([(_search(), "todocoleccion", [result])], TZ)

    assert "&lt;b&gt;" in html
    assert "<b>" not in html
    assert "https://x/1?a=1&amp;b=2" in html


def test_html_foto_grande_enlazada_y_alt_escapado() -> None:
    result = _result(title="Tintín <raro> & «raro»", image_url=_IMAGE_URL)

    _, _, html = compose_results([(_search(), "todocoleccion", [result])], TZ)

    assert f'src="{_IMAGE_LARGE}"' in html
    assert 'alt="Tintín &lt;raro&gt; &amp; «raro»"' in html
    assert (
        '<a href="https://x/1" target="_blank" '
        'style="display:block;text-decoration:none;">'
        f'<img src="{_IMAGE_LARGE}"' in html
    )


def test_html_sin_foto_muestra_bloque() -> None:
    result = _result(image_url=None)

    _, _, html = compose_results([(_search(), "todocoleccion", [result])], TZ)

    assert "Sin foto" in html
    assert "<img" not in html


def test_html_foto_con_url_que_no_se_puede_analizar_no_lanza() -> None:
    result = _result(image_url="http://[::1")

    _, _, html = compose_results([(_search(), "todocoleccion", [result])], TZ)

    assert 'src="http://[::1"' in html


def test_html_insignia_de_subasta_con_fecha() -> None:
    ends = datetime(2026, 10, 17, 17, 28, tzinfo=timezone.utc)
    result = _result(is_auction=True, auction_ends_at=ends)

    _, _, html = compose_results([(_search(), "todocoleccion", [result])], TZ)

    assert "Subasta · termina 17/10 19:28" in html
    assert 'class="x-b-acc x-badge"' in html
    assert "puja actual" in html


def test_html_marcas_resubido_y_reaparece() -> None:
    result = _result(relist_of=7, reappeared=True)

    _, _, html = compose_results([(_search(), "todocoleccion", [result])], TZ)

    assert ">Resubido</span>" in html
    assert ">Anuncio antiguo que reaparece</span>" in html


def test_html_cabecera_con_numero_de_nuevos() -> None:
    groups = [(_search(), "todocoleccion", [_result(1), _result(2)])]

    _, _, html = compose_results(groups, TZ)

    assert ">2 anuncios nuevos</h1>" in html
    assert "en «tintin» · todocoleccion" in html
    assert "2 anuncios nuevos en «tintin» (todocoleccion)" in html


def test_html_varios_grupos_con_titulo() -> None:
    groups = [
        (_search(1), "todocoleccion", [_result(1)]),
        (_search(2, "omega"), "Wallapop", [_result(2)]),
    ]

    _, _, html = compose_results(groups, TZ)

    assert "«tintin»" in html
    assert "«omega»" in html
    assert "en 2 búsquedas" in html
    assert 'class="x-sep"' in html


def test_html_compra_directa_solo_en_tiendas_con_subastas() -> None:
    todocoleccion = _result(is_auction=False)
    wallapop = _result(is_auction=False)

    _, _, html_tc = compose_results(
        [(_search(), "todocoleccion", [todocoleccion])], TZ
    )
    _, _, html_wp = compose_results(
        [(_search(source_id="wallapop"), "Wallapop", [wallapop])], TZ
    )

    assert ">Compra directa</span>" in html_tc
    assert "Compra directa" not in html_wp


def test_html_sin_precio() -> None:
    result = _result(price_cents=None)

    _, _, html = compose_results([(_search(), "todocoleccion", [result])], TZ)

    assert ">Sin precio</p>" in html


def test_html_puja_actual_ausente_sin_subasta() -> None:
    result = _result(is_auction=False)

    _, _, html = compose_results([(_search(), "todocoleccion", [result])], TZ)

    assert "puja actual" not in html


def test_html_subasta_sin_fecha() -> None:
    result = _result(is_auction=True, auction_ends_at=None)

    _, _, html = compose_results([(_search(), "todocoleccion", [result])], TZ)

    assert ">Subasta</span>" in html
    assert "termina" not in html


def test_html_linea_de_grupo_uno_y_varios() -> None:
    groups = [
        (_search(1), "todocoleccion", [_result(1)]),
        (_search(2, "omega"), "Wallapop", [_result(2), _result(3)]),
    ]

    _, _, html = compose_results(groups, TZ)

    assert "todocoleccion · 1 nuevo" in html
    assert "Wallapop · 2 nuevos" in html


def test_html_preencabezado_multigrupo() -> None:
    groups = [
        (_search(1), "todocoleccion", [_result(1)]),
        (_search(2, "omega"), "Wallapop", [_result(2), _result(3)]),
    ]

    _, _, html = compose_results(groups, TZ)

    assert "3 anuncios nuevos en 2 búsquedas: «tintin», «omega»" in html


def test_html_orden_de_insignias() -> None:
    ends = datetime(2026, 10, 17, 17, 28, tzinfo=timezone.utc)
    result = _result(
        is_auction=True, auction_ends_at=ends, relist_of=7, reappeared=True
    )

    _, _, html = compose_results([(_search(), "todocoleccion", [result])], TZ)

    assert html.index('class="x-b-acc x-badge"') < html.index(">Resubido</span>")
    assert html.index(">Resubido</span>") < html.index(
        ">Anuncio antiguo que reaparece</span>"
    )


def test_html_sin_insignias_no_emite_fila() -> None:
    result = _result(is_auction=False)

    _, _, html = compose_results(
        [(_search(source_id="wallapop"), "Wallapop", [result])], TZ
    )

    assert "margin:2px 0 0;font-size:0;line-height:0;" not in html


def test_rejilla_par_dos_tarjetas_sin_celda_vacia() -> None:
    html = _html_of([(_search(), "todocoleccion", [_result(1), _result(2)])])

    assert html.count('class="x-row"') == 1
    assert html.count(_CARD_CELL) == 2
    assert _EMPTY_CELL not in html


def test_rejilla_impar_deja_celda_vacia_en_la_ultima_fila() -> None:
    results = [_result(1), _result(2), _result(3)]

    html = _html_of([(_search(), "todocoleccion", results)])

    assert html.count('class="x-row"') == 2
    assert html.count(_CARD_CELL) == 3
    assert html.count(_EMPTY_CELL) == 1


def test_rejilla_anchos_288_24_288_como_atributos_y_porcentajes() -> None:
    html = _html_of([(_search(), "todocoleccion", [_result(1), _result(2)])])

    assert (
        'width="288" valign="top" class="x-card" bgcolor="#FCFCFD" '
        'style="width:48%;background-color:#FCFCFD;border-radius:12px;"'
    ) in html
    assert '<td width="24" style="width:4%;' in html
    assert "table-layout:fixed" in html


def test_rejilla_cada_grupo_tiene_sus_filas() -> None:
    groups = [
        (_search(1), "todocoleccion", [_result(1)]),
        (_search(2, "omega"), "Wallapop", [_result(2)]),
    ]

    html = _html_of(groups)

    assert html.count('class="x-row"') == 2
    assert html.count(_EMPTY_CELL) == 2
    assert 'height="8" style="height:8px;' in html


def test_rejilla_orden_izquierda_derecha_y_arriba_abajo() -> None:
    results = [
        _result(1, title="Alfa", url="https://x/alfa"),
        _result(2, title="Beta", url="https://x/beta"),
        _result(3, title="Gamma", url="https://x/gamma"),
    ]

    html = _html_of([(_search(), "todocoleccion", results)])

    positions = [html.index(f"https://x/{name}") for name in ("alfa", "beta", "gamma")]
    assert positions == sorted(positions)
    assert html.index('class="x-row"') < positions[0]
    assert positions[1] < html.index('class="x-row"', html.index('class="x-row"') + 1)
    for title in ("Alfa", "Beta", "Gamma"):
        assert html.count(f">{title}</a>") == 1


def test_foto_288_con_max_height_y_caja() -> None:
    html = _html_of([(_search(), "todocoleccion", [_result(1)])])

    assert 'width="288" class="x-img"' in html
    assert "max-height:288px" in html
    assert 'height="288" class="x-card x-photo"' in html


def test_sin_foto_caja_de_288() -> None:
    html = _html_of([(_search(), "todocoleccion", [_result(image_url=None)])])

    assert 'height="288" class="x-nophoto x-fg3 x-photo"' in html
    assert ">Sin foto</td>" in html


def test_media_movil_presente() -> None:
    html = _html_of([(_search(), "todocoleccion", [_result(1)])])

    assert "@media (max-width:620px)" in html
    for rule in (
        ".x-row{padding-bottom:12px",
        ".x-photo{height:168px",
        ".x-img{max-height:168px",
        ".x-body{padding:10px 10px 12px",
        ".x-badge{margin:4px 4px 0 0 !important;padding:3px 8px",
    ):
        assert rule in html


def test_tamanos_de_precio_titulo_e_insignias() -> None:
    result = _result(is_auction=True, auction_ends_at=None)

    html = _html_of([(_search(), "todocoleccion", [result])])

    assert "font-size:20px;line-height:26px;font-weight:700" in html
    assert '<span style="white-space:nowrap;">100,00' in html
    assert "margin:4px 0 0;font-size:15px;line-height:20px" in html
    assert "margin:6px 6px 0 0;padding:4px 10px;border-radius:12px" in html
    assert 'white-space:nowrap;">puja actual' in html
    assert "font-size:13px;line-height:18px;color:#505763;" in html
    badge = html[html.index('class="x-b-acc x-badge"') :].split("</span>")[0]
    assert "nowrap" not in badge


def test_sin_precio_tamano_de_rejilla() -> None:
    html = _html_of([(_search(), "todocoleccion", [_result(price_cents=None)])])

    assert 'class="x-fg3 x-noprice"' in html
    assert "font-size:16px;line-height:26px" in html


def test_titulo_largo_no_se_recorta() -> None:
    title = ("Tintín " * 40).strip()

    html = _html_of([(_search(), "todocoleccion", [_result(title=title)])])

    assert title in html


def test_texto_marcas_y_hora_local_de_subasta() -> None:
    ends = datetime(2026, 10, 17, 17, 28, tzinfo=timezone.utc)
    result = _result(
        is_auction=True, auction_ends_at=ends, relist_of=7, reappeared=True
    )

    _, text, _ = compose_results([(_search(), "todocoleccion", [result])], TZ)

    assert "Subasta · termina 17/10 19:28" in text
    assert "resubido" in text
    assert "anuncio antiguo que reaparece" in text


def test_texto_sin_precio() -> None:
    result = _result(price_cents=None)

    _, text, _ = compose_results([(_search(), "todocoleccion", [result])], TZ)

    assert "sin precio" in text


def test_compose_empty_alert() -> None:
    subject, text = compose_empty_alert(_search(), "Wallapop", 3)

    assert "«tintin»" in subject
    assert "Wallapop" in subject
    assert "lleva 3 pasadas sin resultados" in text
    assert "puede que la tienda haya cambiado" in text
