"""Pruebas del módulo `chart`."""

import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from rastro.chart import detail_chart, weekly_bars_svg
from rastro.db import Reading

MADRID = ZoneInfo("Europe/Madrid")
UTC = timezone.utc
BASE = datetime(2026, 3, 3, 8, 0, tzinfo=UTC)

CHART_EMPTY = (
    '<div class="chart-empty" style="height: var(--chart-h)">'
    "<p>La gráfica aparece a partir de la segunda lectura.</p></div>"
)


def _readings(prices: list[int | None], step: timedelta = timedelta(hours=1)) -> list[Reading]:
    return [
        Reading(
            id=index,
            item_id=1,
            taken_at=BASE + step * index,
            price_cents=price,
            available=price is not None,
        )
        for index, price in enumerate(prices)
    ]


# --- detail_chart: sin datos ----------------------------------------------


def test_detail_chart_without_readings() -> None:
    assert detail_chart(7, [], None, None, MADRID) == CHART_EMPTY


def test_detail_chart_single_priced_reading() -> None:
    assert detail_chart(7, _readings([20000]), None, None, MADRID) == CHART_EMPTY


def test_detail_chart_same_instant() -> None:
    readings = _readings([20000, 25000], step=timedelta(0))
    assert detail_chart(7, readings, None, None, MADRID) == CHART_EMPTY


# --- detail_chart: ticks, umbrales y eje y --------------------------------


_PRICES_180_250 = [18000, 25000, 20000, 22000, 24000]


def _detail(prices: list[int | None] = _PRICES_180_250) -> str:
    return detail_chart(7, _readings(prices, timedelta(days=1)), None, None, MADRID)


def test_detail_chart_ticks_without_thresholds() -> None:
    out = _detail()
    assert '<span style="--y:4">260\xa0€</span>' in out
    assert '<span style="--y:96">180\xa0€</span>' in out
    assert out.count('class="chart__grid"') == 1


def test_detail_chart_below_threshold_expands_domain() -> None:
    out = detail_chart(7, _readings(_PRICES_180_250, timedelta(days=1)), 15000, None, MADRID)
    assert '<span style="--y:96">150\xa0€</span>' in out
    assert '<span style="--y:4">250\xa0€</span>' in out


def test_detail_chart_aria_label() -> None:
    out = _detail()
    assert (
        'aria-label="Precio del 3 mar 2026 al 7 mar 2026: '
        'mínimo 180,00\xa0€, máximo 250,00\xa0€, actual 240,00\xa0€."' in out
    )


def test_detail_chart_above_threshold_out_of_range_by_top() -> None:
    out = detail_chart(7, _readings(_PRICES_180_250, timedelta(days=1)), None, 30000, MADRID)
    assert 'class="chart__thr chart__thr--above" style="--y:0"' in out
    assert "Aviso &gt; 300,00\xa0€ · fuera de escala" in out


def test_detail_chart_tick_label_uses_format_eur_when_step_not_multiple_of_100() -> None:
    out = detail_chart(7, _readings([12000, 12900], timedelta(days=1)), None, None, MADRID)
    assert ">122,50\xa0€</span>" in out
    assert ">130,00\xa0€</span>" in out


def test_detail_chart_above_threshold() -> None:
    out = detail_chart(7, _readings(_PRICES_180_250, timedelta(days=1)), None, 22000, MADRID)
    assert 'class="chart__thr chart__thr--above" style="--y:50"' in out
    assert "Aviso &gt; 220,00\xa0€" in out


def test_detail_chart_threshold_expansion_uses_original_range() -> None:
    # 130 € queda fuera del rango original (±0,5·span de 180–250 €) aunque 150 €
    # ya haya ampliado el dominio: no debe ampliarlo más.
    out = detail_chart(7, _readings(_PRICES_180_250, timedelta(days=1)), 15000, 13000, MADRID)
    assert '<span style="--y:96">150\xa0€</span>' in out
    assert '<span style="--y:4">250\xa0€</span>' in out
    assert 'class="chart__thr chart__thr--above" style="--y:100"' in out


def test_detail_chart_threshold_out_of_range() -> None:
    out = detail_chart(7, _readings(_PRICES_180_250, timedelta(days=1)), 1000, None, MADRID)
    assert 'class="chart__thr chart__thr--below" style="--y:100"' in out
    assert "fuera de escala" in out


def test_detail_chart_threshold_escapes_comparator() -> None:
    out = detail_chart(7, _readings(_PRICES_180_250, timedelta(days=1)), 15000, None, MADRID)
    assert "Aviso &lt; 150,00\xa0€" in out


# --- detail_chart: trazo en escalones -------------------------------------


def test_detail_chart_missing_stock_breaks_line() -> None:
    readings = _readings([10000, None, 12000, 11000], timedelta(days=1))
    out = detail_chart(7, readings, None, None, MADRID)
    match = re.search(r'class="chart__line" d="([^"]*)"', out)
    assert match is not None
    assert match.group(1).count("M") == 2


def test_detail_chart_missing_stock_uses_last_known_price() -> None:
    readings = _readings([10000, 15000, None, 12000], timedelta(days=1))
    out = detail_chart(7, readings, None, None, MADRID)
    match = re.search(r'<rect[^>]*data-price="Sin stock"[^>]*/>', out)
    assert match is not None
    assert 'data-y="38.5"' in match.group(0)


def test_detail_chart_missing_stock_before_any_price_uses_first_price() -> None:
    out = detail_chart(7, _readings([None, 12000, 13000], timedelta(days=1)), None, None, MADRID)
    match = re.search(r'<rect[^>]*data-price="Sin stock"[^>]*/>', out)
    assert match is not None
    assert 'data-y="96"' in match.group(0)


def test_detail_chart_missing_stock_as_last_reading_has_no_final_h1000() -> None:
    out = detail_chart(7, _readings([10000, 12000, None], timedelta(days=1)), None, None, MADRID)
    match = re.search(r'class="chart__line" d="([^"]*)"', out)
    assert match is not None
    line = match.group(1)
    assert line.endswith("H1000")
    assert line.count("H1000") == 1


# --- detail_chart: marcadores ---------------------------------------------


def test_detail_chart_markers_repeated_max_and_last_min() -> None:
    readings = _readings([20000, 10000, 20000, 5000], timedelta(days=1))
    out = detail_chart(7, readings, None, None, MADRID)

    assert '<span class="chart__mark chart__mark--max"' in out
    assert "máx 200,00\xa0€" in out
    assert "chart__mark--min" not in out
    assert "chart__mark--last" in out


def test_detail_chart_marker_start_and_end() -> None:
    prices = [30000, 20000, 20000, 20000, 20000, 20000, 20000, 20000, 10000, 25000]
    out = detail_chart(7, _readings(prices, timedelta(days=1)), None, None, MADRID)

    assert '<span class="chart__mark chart__mark--max chart__mark--start"' in out
    assert '<span class="chart__mark chart__mark--min chart__mark--end"' in out


# --- detail_chart: eje x --------------------------------------------------


def test_detail_chart_x_axis_same_day() -> None:
    readings = _readings([10000, 12000, 11000, 13000, 12500], timedelta(hours=6))
    out = detail_chart(7, readings, None, None, MADRID)
    assert re.search(r'<span style="--x:0">\d\d:\d\d</span>', out)


def test_detail_chart_x_axis_two_years() -> None:
    readings = [
        Reading(
            id=0,
            item_id=1,
            taken_at=datetime(2025, 3, 3, 8, tzinfo=UTC),
            price_cents=20000,
            available=True,
        ),
        Reading(
            id=1,
            item_id=1,
            taken_at=datetime(2026, 3, 3, 8, tzinfo=UTC),
            price_cents=25000,
            available=True,
        ),
    ]
    out = detail_chart(7, readings, None, None, MADRID)
    assert '<span style="--x:0">3 mar 25</span>' in out


# --- detail_chart: zonas de acierto y degradado ---------------------------


def test_detail_chart_600_readings_300_rects() -> None:
    readings = [
        Reading(
            id=index,
            item_id=1,
            taken_at=BASE + timedelta(days=index // 2, hours=12 * (index % 2)),
            price_cents=10000 + (index // 2),
            available=True,
        )
        for index in range(600)
    ]
    out = detail_chart(7, readings, None, None, MADRID)
    assert out.count("<rect ") == 300


def test_detail_chart_gradient_uses_item_id() -> None:
    out = _detail()
    assert 'id="area-7"' in out
    assert 'fill="url(#area-7)"' in out


def test_weekly_bars_sin_semanas_es_vacio() -> None:
    assert weekly_bars_svg([]) == ""


def test_weekly_bars_lleva_los_numeros_en_el_texto_alternativo() -> None:
    weeks = [(date(2026, 9, 28), 3), (date(2026, 10, 5), 0), (date(2026, 10, 12), 5)]
    out = weekly_bars_svg(weeks)

    assert 'role="img"' in out
    assert "semana del 28 sep: 3" in out
    assert "semana del 12 oct: 5" in out
    assert out.count('class="weekly__bar"') == 3
