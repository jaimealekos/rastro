"""Pruebas del módulo `alerts`."""

from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from rastro.alerts import (
    AlertDecision,
    compose_alert,
    compose_auction_alert,
    evaluate,
    price_changed,
)

MADRID = ZoneInfo("Europe/Madrid")


# --- evaluate ---------------------------------------------------------------


def test_evaluate_fires_below() -> None:
    decision = evaluate(15000, 20000, None, False, False)
    assert decision == AlertDecision(
        fire_below=True, fire_above=False, below_fired=True, above_fired=False
    )


def test_evaluate_below_already_fired_does_not_refire() -> None:
    decision = evaluate(15000, 20000, None, True, False)
    assert decision.fire_below is False
    assert decision.below_fired is True


def test_evaluate_below_rearms_when_condition_false() -> None:
    decision = evaluate(25000, 20000, None, True, False)
    assert decision.fire_below is False
    assert decision.below_fired is False


def test_evaluate_below_threshold_is_inclusive() -> None:
    decision = evaluate(20000, 20000, None, False, False)
    assert decision.fire_below is True
    assert decision.below_fired is True


def test_evaluate_above_threshold_is_inclusive() -> None:
    decision = evaluate(10000, None, 10000, False, False)
    assert decision.fire_above is True
    assert decision.above_fired is True


def test_evaluate_above_rearms_when_condition_false() -> None:
    decision = evaluate(5000, None, 10000, False, True)
    assert decision.fire_above is False
    assert decision.above_fired is False


def test_evaluate_no_price_keeps_state() -> None:
    decision = evaluate(None, 20000, 10000, True, True)
    assert decision == AlertDecision(
        fire_below=False, fire_above=False, below_fired=True, above_fired=True
    )


def test_evaluate_both_thresholds_only_above() -> None:
    decision = evaluate(30000, 20000, 25000, False, False)
    assert decision.fire_below is False
    assert decision.fire_above is True
    assert decision.below_fired is False
    assert decision.above_fired is True


def test_evaluate_none_threshold_resets_fired() -> None:
    decision = evaluate(30000, None, None, True, True)
    assert decision.fire_below is False
    assert decision.fire_above is False
    assert decision.below_fired is False
    assert decision.above_fired is False


def test_evaluate_sequence_fires_exactly_twice() -> None:
    prices = [25000, 19000, 18000, 21000, 19500]
    below_fired = False
    fired_at: list[int] = []
    for index, price in enumerate(prices):
        decision = evaluate(price, 20000, None, below_fired, False)
        if decision.fire_below:
            fired_at.append(index)
        below_fired = decision.below_fired
    assert fired_at == [1, 4]


# --- price_changed ----------------------------------------------------------


def test_price_changed_solo_con_dos_precios_distintos() -> None:
    assert price_changed(None, 100) is False
    assert price_changed(100, None) is False
    assert price_changed(None, None) is False
    assert price_changed(100, 100) is False
    assert price_changed(100, 200) is True
    assert price_changed(200, 100) is True


# --- compose_alert ----------------------------------------------------------


def test_compose_alert_below_with_previous() -> None:
    subject, body = compose_alert(
        "below", "Auriculares", "Amazon.es", "https://x/p", 15000, 20000, 25000
    )
    assert subject == "Auriculares ha bajado a 150,00\xa0€"
    assert body == (
        "Auriculares\n"
        "Tienda: Amazon.es\n"
        "Precio actual: 150,00\xa0€\n"
        "Precio anterior: 250,00\xa0€\n"
        "Tu umbral: baja de 200,00\xa0€\n"
        "\n"
        "https://x/p"
    )


def test_compose_alert_above_without_previous() -> None:
    subject, body = compose_alert(
        "above", "Teclado", "PcComponentes", "https://x/t", 30000, 25000, None
    )
    assert subject == "Teclado ha subido a 300,00\xa0€"
    assert body == (
        "Teclado\n"
        "Tienda: PcComponentes\n"
        "Precio actual: 300,00\xa0€\n"
        "Tu umbral: sube de 250,00\xa0€\n"
        "\n"
        "https://x/t"
    )


def test_compose_alert_change_bajada_sin_umbral() -> None:
    subject, body = compose_alert(
        "change", "Auriculares", "Amazon.es", "https://x/p", 15000, None, 25000
    )
    assert subject == "Auriculares ha bajado a 150,00\xa0€"
    assert body == (
        "Auriculares\n"
        "Tienda: Amazon.es\n"
        "Precio actual: 150,00\xa0€\n"
        "Precio anterior: 250,00\xa0€\n"
        "Tu alerta: cualquier cambio de precio\n"
        "\n"
        "https://x/p"
    )


def test_compose_alert_change_subida_sin_umbral() -> None:
    subject, body = compose_alert(
        "change", "Teclado", "PcComponentes", "https://x/t", 30000, None, 25000
    )
    assert subject == "Teclado ha subido a 300,00\xa0€"
    assert body == (
        "Teclado\n"
        "Tienda: PcComponentes\n"
        "Precio actual: 300,00\xa0€\n"
        "Precio anterior: 250,00\xa0€\n"
        "Tu alerta: cualquier cambio de precio\n"
        "\n"
        "https://x/t"
    )


def test_compose_alert_truncates_long_title_in_subject() -> None:
    title = "T" * 80
    subject, body = compose_alert("below", title, "Amazon.es", "https://x/p", 100, 200, None)
    assert subject == f"{'T' * 60}… ha bajado a 1,00\xa0€"
    assert body.startswith(title + "\n")


def test_compose_alert_con_alias_anade_el_producto() -> None:
    subject, body = compose_alert(
        "below",
        "Corto",
        "Amazon.es",
        "https://x/p",
        15000,
        20000,
        25000,
        product_title="Nombre largo de la tienda",
    )
    assert subject == "Corto ha bajado a 150,00\xa0€"
    assert body == (
        "Corto\n"
        "Producto: Nombre largo de la tienda\n"
        "Tienda: Amazon.es\n"
        "Precio actual: 150,00\xa0€\n"
        "Precio anterior: 250,00\xa0€\n"
        "Tu umbral: baja de 200,00\xa0€\n"
        "\n"
        "https://x/p"
    )


def test_compose_alert_unknown_kind() -> None:
    with pytest.raises(ValueError, match="Tipo de alerta"):
        compose_alert("x", "T", "Amazon.es", "https://x/p", 100, 200, None)


# --- compose_auction_alert --------------------------------------------------


def _auction_item(title: str, url: str, alias: str | None = None) -> SimpleNamespace:
    """Artículo mínimo: `compose_auction_alert` lee título, alias, nombre y url."""
    return SimpleNamespace(
        title=title,
        alias=alias,
        has_alias=bool(alias and alias.strip()),
        display_name=alias or title,
        url=url,
    )


def test_compose_auction_alert_asunto_y_cuerpo() -> None:
    subject, body = compose_auction_alert(
        _auction_item("Tintín original", "https://www.todocoleccion.net/lote/tintin"),
        datetime(2026, 10, 17, 17, 28, tzinfo=timezone.utc),
        15000,
        MADRID,
    )
    assert subject == "La subasta de Tintín original termina a las 19:28"
    assert body == (
        "Tintín original\n"
        "Precio actual: 150,00\xa0€\n"
        "Termina: 17 oct 19:28\n"
        "\n"
        "https://www.todocoleccion.net/lote/tintin"
    )


def test_compose_auction_alert_recorta_el_titulo() -> None:
    title = "T" * 80
    subject, body = compose_auction_alert(
        _auction_item(title, "https://x/p"),
        datetime(2026, 10, 17, 17, 28, tzinfo=timezone.utc),
        100,
        MADRID,
    )
    assert subject == f"La subasta de {'T' * 60}… termina a las 19:28"
    assert body.startswith(title + "\n")


def test_compose_auction_alert_sin_precio() -> None:
    _, body = compose_auction_alert(
        _auction_item("Lote", "https://x/p"),
        datetime(2026, 10, 17, 17, 28, tzinfo=timezone.utc),
        None,
        MADRID,
    )
    assert "Precio actual: sin precio" in body


def test_compose_auction_alert_con_alias() -> None:
    subject, body = compose_auction_alert(
        _auction_item("Nombre de la tienda", "https://x/p", alias="Corto"),
        datetime(2026, 10, 17, 17, 28, tzinfo=timezone.utc),
        15000,
        MADRID,
    )
    assert subject == "La subasta de Corto termina a las 19:28"
    assert body.startswith("Corto\nProducto: Nombre de la tienda\n")
