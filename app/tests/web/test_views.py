"""Pruebas del módulo `web.views`: datos derivados para las plantillas."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from rastro.db import Event, Item, SearchResult
from rastro.web import views

NOW = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
TZ = ZoneInfo("Europe/Madrid")


def _item(**overrides: object) -> Item:
    base: dict[str, object] = {
        "id": 1,
        "store_id": "amazon",
        "url": "https://www.amazon.es/dp/B0TEST1234",
        "title": "Producto",
        "image_url": None,
        "refresh_hours": None,
        "alert_below_cents": None,
        "alert_above_cents": None,
        "alert_below_fired": False,
        "alert_above_fired": False,
        "last_price_cents": 10000,
        "last_available": True,
        "last_checked_at": NOW,
        "last_error": None,
        "next_check_at": NOW + timedelta(hours=1),
        "created_at": NOW,
    }
    base.update(overrides)
    return Item(**base)  # type: ignore[arg-type]


def test_item_state_por_prioridad() -> None:
    assert views.item_state(_item(last_error="fallo", last_checked_at=None), True) == "error"
    assert views.item_state(_item(last_checked_at=None), True) == "paused"
    assert views.item_state(_item(last_checked_at=None), False) == "pending"
    assert views.item_state(_item(last_available=False), False) == "nostock"
    assert views.item_state(_item(), False) == "ok"


def test_alert_state() -> None:
    assert views.alert_state(_item()) == "none"
    assert views.alert_state(_item(alert_below_cents=9000)) == "armed"
    assert views.alert_state(_item(alert_below_cents=9000, alert_below_fired=True)) == "fired"
    assert views.alert_state(_item(alert_above_fired=True)) == "fired"


def test_alert_state_con_aviso_de_cualquier_cambio() -> None:
    assert views.alert_state(_item(alert_any_change=True)) == "armed"
    assert views.alert_state(_item(alert_any_change=True, alert_below_fired=True)) == "fired"


def test_variation_textos() -> None:
    baja = views.variation(21990, 22990)
    assert baja.kind == "down"
    assert baja.icon == "i-arrow-down"
    assert baja.text == "\u221210,00\xa0\u20ac · \u22124,3\xa0%"

    sube = views.variation(27990, 22990)
    assert sube.kind == "up"
    assert sube.icon == "i-arrow-up"
    assert sube.text == "+50,00\xa0\u20ac · +21,7\xa0%"

    igual = views.variation(22990, 22990)
    assert igual.kind == "flat"
    assert igual.icon == "i-equal"
    assert igual.text == "sin cambios"

    primera = views.variation(22990, None)
    assert primera.kind == "flat"
    assert primera.icon is None
    assert primera.text == "primera lectura"

    assert views.variation(None, 22990).kind == "none"


def test_cycle_state_stale_a_tres_intervalos() -> None:
    assert views.cycle_state(None, NOW, 60) == "none"
    assert views.cycle_state(NOW - timedelta(seconds=179), NOW, 60) == "ok"
    assert views.cycle_state(NOW - timedelta(seconds=180), NOW, 60) == "ok"
    assert views.cycle_state(NOW - timedelta(seconds=181), NOW, 60) == "stale"
    assert views.cycle_state(NOW - timedelta(seconds=200), NOW, 60) == "stale"


def test_parse_price_input() -> None:
    assert views.parse_price_input("1.299,90") == 129990
    assert views.parse_price_input("199.9") == 19990
    assert views.parse_price_input("199,9") == 19990
    assert views.parse_price_input("199") == 19900
    assert views.parse_price_input("  ") is None
    with pytest.raises(ValueError):
        views.parse_price_input("abc")


def test_format_price_input_sin_simbolo_ni_miles() -> None:
    assert views.format_price_input(19990) == "199,90"
    assert views.format_price_input(129990) == "1299,90"


def test_parse_item_settings() -> None:
    incoherente = views.parse_item_settings("6", "300", "200", "", 1, 720, alias_raw="")
    assert incoherente.errors == {
        "alert_below": "Tiene que ser menor que el umbral de «Avisar si sube de»."
    }
    assert incoherente.refresh_hours == 6
    assert incoherente.alert_below_cents == 30000

    vacio = views.parse_item_settings("", "", "", "", 1, 720, alias_raw="")
    assert vacio.refresh_hours is None
    assert vacio.alert_below_cents is None
    assert vacio.errors == {}

    malo = views.parse_item_settings("0", "abc", "", "", 1, 720, alias_raw="")
    assert "refresh_hours" in malo.errors
    assert malo.errors["alert_below"] == "Escribe un precio como 199,90."


def test_parse_item_settings_aviso_de_cualquier_cambio() -> None:
    assert (
        views.parse_item_settings("", "", "", "1", 1, 720, alias_raw="").alert_any_change
        is True
    )
    assert (
        views.parse_item_settings("", "", "", "", 1, 720, alias_raw="").alert_any_change
        is False
    )


def test_parse_item_settings_guarda_y_valida_alias() -> None:
    assert (
        views.parse_item_settings("", "", "", "", 1, 720, alias_raw="  Corto  ").alias
        == "Corto"
    )
    malo = views.parse_item_settings("", "", "", "", 1, 720, alias_raw="x" * 81)
    assert malo.alias is None
    assert malo.errors == {"alias": "El alias admite 80 caracteres como máximo."}


def test_parse_alias_recorta_corta_y_limita() -> None:
    assert views.parse_alias("  Corto  ") == ("Corto", None)
    assert views.parse_alias("   ") == (None, None)
    assert views.parse_alias("") == (None, None)
    assert views.parse_alias("x" * 80) == ("x" * 80, None)
    assert views.parse_alias("x" * 81) == (None, "El alias admite 80 caracteres como máximo.")


def test_item_settings_form_devuelve_alert_any_change() -> None:
    assert views.item_settings_form(_item(alert_any_change=True))["alert_any_change"] is True
    assert views.item_settings_form(_item())["alert_any_change"] is False


def test_item_settings_form_incluye_alias() -> None:
    assert views.item_settings_form(_item(alias="Corto"))["alias"] == "Corto"
    assert views.item_settings_form(_item())["alias"] == ""


def test_group_events_titulos_de_dia() -> None:
    events = [
        Event(3, NOW, "info", None, None, "hoy"),
        Event(2, NOW - timedelta(days=1), "warning", None, None, "ayer"),
        Event(1, NOW - timedelta(days=5), "error", None, None, "antes"),
    ]

    groups = views.group_events(events, TZ, NOW)

    assert [g.title for g in groups] == ["Hoy · 30 sep", "Ayer · 29 sep", "25 sep 2026"]
    assert [len(g.events) for g in groups] == [1, 1, 1]


def test_parse_price_input_rechaza_tres_decimales_con_coma() -> None:
    with pytest.raises(ValueError):
        views.parse_price_input("199,999")


def test_parse_price_input_aplica_el_tope() -> None:
    assert views.parse_price_input("10.000.000") == views.MAX_PRICE_CENTS
    with pytest.raises(ValueError):
        views.parse_price_input("10.000.001")


def test_tope_de_precio_da_el_mensaje_de_precio() -> None:
    parsed = views.parse_item_settings("", "10.000.001", "", "", 1, 720, alias_raw="")
    assert parsed.errors == {"alert_below": "Escribe un precio como 199,90."}


def _result(**overrides: object) -> SearchResult:
    base: dict[str, object] = {
        "id": 1,
        "search_id": 2,
        "listing_id": "1",
        "title": "Título",
        "url": "https://tienda/1",
        "price_cents": 1000,
        "image_url": None,
        "seller": None,
        "is_auction": False,
        "auction_ends_at": None,
        "listed_at": None,
        "numeric_id": 1,
        "first_seen_at": NOW,
        "in_baseline": False,
        "relist_of": None,
        "reappeared": False,
        "filtered": False,
        "notified_at": None,
        "seen_at": None,
    }
    base.update(overrides)
    return SearchResult(**base)  # type: ignore[arg-type]


def test_calm_title_solo_cambia_titulos_muy_en_mayusculas() -> None:
    assert views.calm_title("LIBRO DE LOS TOROS 1950") == "Libro de los Toros 1950"
    assert views.calm_title("Un Título Normal de Libro") == "Un Título Normal de Libro"
    assert views.calm_title("ABC DE") == "ABC DE"  # menos de 8 letras
    assert views.calm_title("ABCD EFGH ijkl mnop") == "ABCD EFGH ijkl mnop"  # 50 %


def test_calm_title_respeta_palabras_con_cifras_y_primera_corta() -> None:
    assert views.calm_title("LOS 100 MEJORES DISCOS") == "Los 100 Mejores Discos"
    assert views.calm_title("UN TITULO EN MAYUSCULAS") == "Un Titulo en Mayusculas"


def test_photo_url_vacia_o_generica_es_none() -> None:
    assert views.photo_url(None) is None
    assert views.photo_url("") is None
    assert views.photo_url("https://img/logo/img_no_foto.png") is None
    assert views.photo_url("https://img/foto.jpg") == "https://img/foto.jpg"


def test_ad_notes_orden_y_ramas() -> None:
    ends = datetime(2026, 10, 17, 17, 28, tzinfo=timezone.utc)
    complete = views.ad_notes(
        _result(
            is_auction=True,
            auction_ends_at=ends,
            relist_of=3,
            reappeared=True,
            in_baseline=True,
        ),
        TZ,
    )
    assert complete == [
        "Subasta, termina 17/10 19:28",
        "Resubido",
        "Reaparece",
        "Ya estaba",
    ]
    assert views.ad_notes(_result(is_auction=True), TZ) == ["Subasta"]
    assert views.ad_notes(_result(), TZ) == []


def test_sidebar_status_ramas() -> None:
    assert views.sidebar_status({"state": "stale"}, []) == {
        "kind": "warn",
        "text": "El vigilante no responde",
    }
    assert views.sidebar_status(
        {"state": "ok"}, [{"name": "Amazon.es", "state": "paused"}]
    ) == {"kind": "warn", "text": "Amazon.es en pausa"}
    assert views.sidebar_status(
        {"state": "ok"}, [{"name": "Wallapop", "state": "error"}]
    ) == {"kind": "warn", "text": "Wallapop con error"}
    assert views.sidebar_status(
        {"state": "ok"},
        [
            {"name": "Amazon.es", "state": "paused"},
            {"name": "Wallapop", "state": "error"},
        ],
    ) == {"kind": "warn", "text": "2 tiendas con problemas"}
    assert views.sidebar_status(
        {"state": "ok"}, [{"name": "Amazon.es", "state": "ok"}]
    ) == {"kind": "ok", "text": "Todas las tiendas responden"}


def test_group_by_day_agrupa_por_dia_local() -> None:
    results = [
        _result(id=2, first_seen_at=NOW),
        _result(id=1, first_seen_at=NOW - timedelta(days=1)),
    ]
    groups = views.group_by_day(results, TZ, NOW)
    assert [g["title"] for g in groups] == ["Hoy · 30 sep", "Ayer · 29 sep"]
    assert [[r.id for r in g["ads"]] for g in groups] == [[2], [1]]


def test_safe_url_solo_admite_http_con_host() -> None:
    assert views.safe_url("https://example.com/a?b=1") == "https://example.com/a?b=1"
    assert views.safe_url("http://example.com") == "http://example.com"
    assert views.safe_url("javascript:alert(1)") == "#"
    assert views.safe_url("data:text/html,hola") == "#"
    assert views.safe_url("https://[x") == "#"
    assert views.safe_url("/relativa") == "#"
    assert views.safe_url("") == "#"
    assert views.safe_url(None) == "#"
