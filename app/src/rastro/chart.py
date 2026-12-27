"""Genera el HTML+SVG de la gráfica del detalle y las barras semanales."""

import html
import math
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from rastro import timefmt
from rastro.db import Reading
from rastro.stores.base import format_eur

_VIEW_WIDTH = 1000
_VIEW_HEIGHT = 300
_CHART_TOP = 12.0
_CHART_SPAN = 276.0
_SPAN_FACTOR = 0.02
_DOMAIN_MARGIN = 0.5
_TICK_INTERVALS = 4
_TICK_COUNT = 5
_TICK_FACTORS = (100, 200, 250, 500)
_TICK_MIN_EXPONENT = -2
_TICK_MAX_EXPONENT = 9
_Y_TO_PERCENT = 100.0 / _VIEW_HEIGHT
_X_TO_PERCENT = 100.0 / _VIEW_WIDTH
_HITS_LIMIT = 500
_MARK_START_PERCENT = 15.0
_MARK_END_PERCENT = 85.0
_TWO_DAYS_SECONDS = 2 * 24 * 60 * 60
_X_LABEL_FACTORS = (0.0, 0.25, 0.5, 0.75, 1.0)

_WEEK_BAR_WIDTH = 22.0
_WEEK_BAR_GAP = 8.0
_WEEK_BAR_HEIGHT = 40.0
_WEEK_BAR_MIN = 2.0

_CHART_EMPTY = (
    '<div class="chart-empty" style="height: var(--chart-h)">'
    "<p>La gráfica aparece a partir de la segunda lectura.</p></div>"
)


def _num(value: float, decimals: int) -> str:
    """Número con punto decimal, redondeado y sin ceros finales."""
    text = f"{value:.{decimals}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def _priced(readings: Sequence[Reading]) -> list[Reading]:
    return [r for r in readings if r.price_cents is not None]


def _last_per_day(readings: Sequence[Reading], tz: ZoneInfo) -> list[Reading]:
    """La última lectura de cada día local, conservando el orden temporal."""
    by_day: dict[object, Reading] = {}
    for reading in readings:
        by_day[reading.taken_at.astimezone(tz).date()] = reading
    return list(by_day.values())


def _time_ratio(moment: datetime, first: datetime, last: datetime) -> float:
    return (moment - first).total_seconds() / (last - first).total_seconds()


def _x_axis(moment: datetime, first: datetime, last: datetime) -> float:
    return _VIEW_WIDTH * _time_ratio(moment, first, last)


# --- ejes y precios del detalle -------------------------------------------


def _tick_step(target: float) -> float:
    """El menor `m · 10^k` (m en {100,200,250,500}) que cubre el objetivo."""
    candidates = sorted(
        factor * 10.0**exponent
        for exponent in range(_TICK_MIN_EXPONENT, _TICK_MAX_EXPONENT)
        for factor in _TICK_FACTORS
    )
    for value in candidates:
        if value >= target:
            return value
    raise ValueError(f"Paso de eje fuera de rango: {target}")


def _chart_y(price: int, low: float, high: float) -> float:
    ratio = (price - low) / (high - low)
    return _CHART_TOP + _CHART_SPAN * (1 - ratio)


def _price_percent(price: int, low: float, high: float) -> float:
    return _chart_y(price, low, high) * _Y_TO_PERCENT


def _tick_label(cents: float, step: float) -> str:
    if step % 100 == 0:
        grouped = f"{int(cents) // 100:,}".replace(",", ".")
        return f"{grouped}\xa0€"
    return format_eur(int(round(cents)))


def _domain(
    min_price: int,
    max_price: int,
    below_cents: int | None,
    above_cents: int | None,
) -> tuple[float, float]:
    """Dominio de precios: rango natural ampliado por los umbrales activos."""
    low, high = float(min_price), float(max_price)
    span = max(high - low, high * _SPAN_FACTOR)
    original_low, original_high = low, high
    for cents in (below_cents, above_cents):
        if cents is None:
            continue
        margin = _DOMAIN_MARGIN * span
        if original_low - margin <= cents <= original_high + margin:
            low, high = min(low, float(cents)), max(high, float(cents))
    if high - low < span:
        half = (span - (high - low)) / 2
        low -= half
        high += half
    return low, high


def _ticks(low: float, high: float) -> tuple[list[float], float]:
    step = _tick_step((high - low) / _TICK_INTERVALS)
    base = max(0.0, math.floor(low / step) * step)
    ticks = [base + index * step for index in range(_TICK_COUNT)]
    if ticks[-1] < high:
        ticks.append(base + _TICK_COUNT * step)
    return ticks, step


def _y_axis(
    ticks: Sequence[float],
    step: float,
    d_low: float,
    d_high: float,
) -> tuple[list[str], str]:
    """Rejilla y etiquetas del eje y, del tick mayor al menor."""
    grid: list[str] = []
    spans: list[str] = []
    for tick in reversed(ticks):
        y = _num(_chart_y(tick, d_low, d_high), 2)
        grid.append(
            f'<line x1="0" x2="{_VIEW_WIDTH}" y1="{y}" y2="{y}" '
            f'vector-effect="non-scaling-stroke"/>'
        )
        spans.append(
            f'<span style="--y:{_num(_price_percent(tick, d_low, d_high), 2)}">'
            f"{_tick_label(tick, step)}</span>"
        )
    return grid, "".join(spans)


def _staircase(
    readings: Sequence[Reading],
    first: datetime,
    last: datetime,
    d_low: float,
    d_high: float,
) -> tuple[str, str]:
    """Trazo en escalones y su área; una lectura sin precio corta el tramo."""
    segments: list[tuple[float, str]] = []
    current: str | None = None
    start_x = 0.0
    for reading in readings:
        x = _x_axis(reading.taken_at, first, last)
        if reading.price_cents is None:
            if current is not None:
                current += f"H{_num(x, 2)}"
                segments.append((start_x, current))
                current = None
            continue
        y = _num(_chart_y(reading.price_cents, d_low, d_high), 2)
        if current is None:
            start_x = x
            current = f"M{_num(x, 2)} {y}"
        else:
            current += f"H{_num(x, 2)}V{y}"
    if current is not None:
        current += f"H{_VIEW_WIDTH}"
        segments.append((start_x, current))
    line = "".join(segment for _, segment in segments)
    area = "".join(
        f"{segment}V{_VIEW_HEIGHT}H{_num(start, 2)}Z" for start, segment in segments
    )
    return line, area


def _last_known_prices(readings: Sequence[Reading], first_price: int) -> dict[int, int]:
    """Precio de cada lectura o, si no tiene, el último conocido antes (el primero si no hay)."""
    known: dict[int, int] = {}
    current = first_price
    for reading in readings:
        if reading.price_cents is not None:
            current = reading.price_cents
        known[reading.id] = current
    return known


def _hits(
    readings: Sequence[Reading],
    tz: ZoneInfo,
    first: datetime,
    last: datetime,
    d_low: float,
    d_high: float,
    first_price: int,
) -> list[str]:
    """Zonas de acierto, una por lectura o por día si hay más de 500."""
    represented = _last_per_day(readings, tz) if len(readings) > _HITS_LIMIT else list(readings)
    xs = [_x_axis(reading.taken_at, first, last) for reading in represented]
    known = _last_known_prices(readings, first_price)
    rects: list[str] = []
    for index, reading in enumerate(represented):
        x = xs[index]
        left = 0.0 if index == 0 else (xs[index - 1] + x) / 2
        right = (
            float(_VIEW_WIDTH)
            if index == len(represented) - 1
            else (x + xs[index + 1]) / 2
        )
        price_y = _price_percent(known[reading.id], d_low, d_high)
        if reading.price_cents is None:
            price_text = "Sin stock"
        else:
            price_text = format_eur(reading.price_cents)
        rects.append(
            f'<rect x="{_num(left, 2)}" y="0" width="{_num(right - left, 2)}" '
            f'height="{_VIEW_HEIGHT}" data-price="{html.escape(price_text)}" '
            f'data-at="{html.escape(timefmt.date_time(reading.taken_at, tz))}" '
            f'data-x="{_num(x * _X_TO_PERCENT, 2)}" data-y="{_num(price_y, 2)}"/>'
        )
    return rects


def _thresholds(
    below_cents: int | None,
    above_cents: int | None,
    d_low: float,
    d_high: float,
) -> list[str]:
    spans: list[str] = []
    for kind, cents in (("below", below_cents), ("above", above_cents)):
        if cents is None:
            continue
        if cents > d_high:
            y, suffix = 0.0, " · fuera de escala"
        elif cents < d_low:
            y, suffix = 100.0, " · fuera de escala"
        else:
            y, suffix = _price_percent(cents, d_low, d_high), ""
        comparator = "<" if kind == "below" else ">"
        label = html.escape(f"Aviso {comparator} {format_eur(cents)}") + suffix
        spans.append(
            f'<span class="chart__thr chart__thr--{kind}" style="--y:{_num(y, 2)}" '
            f'aria-hidden="true"><span class="chart__thr-label">{label}</span></span>'
        )
    return spans


def _marker(kind: str, x: float, y: float, label: str) -> str:
    classes = f"chart__mark chart__mark--{kind}"
    percent_text = _num(x * _X_TO_PERCENT, 2)
    percent = float(percent_text)
    if percent < _MARK_START_PERCENT:
        classes += " chart__mark--start"
    elif percent > _MARK_END_PERCENT:
        classes += " chart__mark--end"
    return (
        f'<span class="{classes}" style="--x:{percent_text};--y:{_num(y, 2)}" '
        f'aria-hidden="true"><span class="chart__tag">{html.escape(label)}</span></span>'
    )


def _markers(
    priced: Sequence[Reading],
    prices: Sequence[int],
    min_price: int,
    max_price: int,
    first: datetime,
    last: datetime,
    d_low: float,
    d_high: float,
) -> list[str]:
    """Marcadores de máximo, mínimo y última lectura; se omiten los del final."""
    markers: list[str] = []
    max_index = max(i for i, price in enumerate(prices) if price == max_price)
    min_index = max(i for i, price in enumerate(prices) if price == min_price)
    if max_index != len(priced) - 1:
        reading = priced[max_index]
        markers.append(
            _marker(
                "max",
                _x_axis(reading.taken_at, first, last),
                _price_percent(reading.price_cents, d_low, d_high),
                f"máx {format_eur(reading.price_cents)}",
            )
        )
    if min_index != len(priced) - 1:
        reading = priced[min_index]
        markers.append(
            _marker(
                "min",
                _x_axis(reading.taken_at, first, last),
                _price_percent(reading.price_cents, d_low, d_high),
                f"mín {format_eur(reading.price_cents)}",
            )
        )
    last_reading = priced[-1]
    markers.append(
        f'<span class="chart__mark chart__mark--last" '
        f'style="--x:{_num(_x_axis(last_reading.taken_at, first, last) * _X_TO_PERCENT, 2)};'
        f'--y:{_num(_price_percent(last_reading.price_cents, d_low, d_high), 2)}" '
        f'aria-hidden="true"></span>'
    )
    return markers


def _x_axis_labels(first: datetime, last: datetime, tz: ZoneInfo) -> list[str]:
    duration = (last - first).total_seconds()
    same_year = first.astimezone(tz).year == last.astimezone(tz).year
    spans: list[str] = []
    for factor in _X_LABEL_FACTORS:
        moment = first + timedelta(seconds=duration * factor)
        if duration < _TWO_DAYS_SECONDS:
            text = timefmt.hour_minute(moment, tz)
        elif not same_year:
            text = timefmt.day_month_short_year(moment, tz)
        else:
            text = timefmt.day_month(moment, tz)
        percent = int(round(factor * 100))
        spans.append(f'<span style="--x:{percent}">{html.escape(text)}</span>')
    return spans


# --- detail_chart ---------------------------------------------------------


def _figure(
    item_id: int,
    grid: Sequence[str],
    area: str,
    line: str,
    rects: Sequence[str],
    thresholds: Sequence[str],
    markers: Sequence[str],
    y_spans: str,
    x_spans: Sequence[str],
    aria_label: str,
) -> str:
    lines = [
        '<figure class="chart">',
        '  <div class="chart__frame">',
        '    <div class="chart__y" aria-hidden="true">',
        f"      {y_spans}",
        "    </div>",
        '    <div class="chart__plot" tabindex="0" role="group"',
        '         aria-label="Gráfica interactiva. Usa las flechas izquierda y derecha '
        'para recorrer las lecturas."',
        "         data-chart>",
        f'      <svg class="chart__svg" viewBox="0 0 {_VIEW_WIDTH} {_VIEW_HEIGHT}" '
        'preserveAspectRatio="none" role="img"',
        f'           aria-label="{aria_label}">',
        "        <defs>",
        f'          <linearGradient id="area-{item_id}" x1="0" y1="0" x2="0" y2="1">',
        '            <stop offset="0" class="chart__stop-top"/>'
        '<stop offset="1" class="chart__stop-bottom"/>',
        "          </linearGradient>",
        "        </defs>",
        '        <g class="chart__grid">',
        "          " + "\n          ".join(grid),
        "        </g>",
        f'        <path class="chart__area" d="{area}" fill="url(#area-{item_id})"/>',
        f'        <path class="chart__line" d="{line}" vector-effect="non-scaling-stroke"/>',
        '        <g class="chart__hits">',
        "          " + "\n          ".join(rects),
        "        </g>",
        "      </svg>",
        *[f"      {span}" for span in thresholds],
        *[f"      {marker}" for marker in markers],
        '      <span class="chart__cursor" aria-hidden="true"></span>',
        '      <span class="chart__hover" aria-hidden="true"></span>',
        '      <div class="chart__tip" aria-hidden="true">'
        '<span class="chart__tip-price"></span><span class="chart__tip-date"></span></div>',
        '      <p class="vh" aria-live="polite" data-chart-live></p>',
        "    </div>",
        '    <div class="chart__x" aria-hidden="true">',
        f"      {''.join(x_spans)}",
        "    </div>",
        "  </div>",
        "</figure>",
    ]
    return "\n".join(lines)


def detail_chart(
    item_id: int,
    readings: Sequence[Reading],
    below_cents: int | None,
    above_cents: int | None,
    tz: ZoneInfo,
) -> str:
    """HTML de la gráfica de histórico del detalle."""
    priced = _priced(readings)
    if len(priced) < 2 or readings[0].taken_at == readings[-1].taken_at:
        return _CHART_EMPTY

    first, last = readings[0].taken_at, readings[-1].taken_at
    prices = [r.price_cents for r in priced]
    min_price, max_price = min(prices), max(prices)

    low, high = _domain(min_price, max_price, below_cents, above_cents)
    ticks, step = _ticks(low, high)
    d_low, d_high = ticks[0], ticks[-1]

    grid, y_spans = _y_axis(ticks, step, d_low, d_high)
    line, area = _staircase(readings, first, last, d_low, d_high)
    rects = _hits(readings, tz, first, last, d_low, d_high, priced[0].price_cents)
    thresholds = _thresholds(below_cents, above_cents, d_low, d_high)
    markers = _markers(priced, prices, min_price, max_price, first, last, d_low, d_high)
    x_spans = _x_axis_labels(first, last, tz)
    aria_label = html.escape(
        f"Precio del {timefmt.day_month_year(first, tz)} al "
        f"{timefmt.day_month_year(last, tz)}: "
        f"mínimo {format_eur(min_price)}, máximo {format_eur(max_price)}, "
        f"actual {format_eur(priced[-1].price_cents)}."
    )

    return _figure(
        item_id, grid, area, line, rects, thresholds, markers, y_spans, x_spans, aria_label
    )


# --- barras semanales de una búsqueda -------------------------------------


def weekly_bars_svg(weeks: Sequence[tuple[date, int]]) -> str:
    """Barras de los resultados nuevos por semana; el texto alternativo lleva los números."""
    if not weeks:
        return ""
    width = len(weeks) * _WEEK_BAR_WIDTH + (len(weeks) - 1) * _WEEK_BAR_GAP
    tallest = max((count for _, count in weeks), default=0) or 1
    bars: list[str] = []
    for index, (start, count) in enumerate(weeks):
        height = _WEEK_BAR_MIN + (_WEEK_BAR_HEIGHT - _WEEK_BAR_MIN) * count / tallest
        x = index * (_WEEK_BAR_WIDTH + _WEEK_BAR_GAP)
        y = _WEEK_BAR_HEIGHT - height
        bars.append(
            f'<rect class="weekly__bar" x="{_num(x, 2)}" y="{_num(y, 2)}" '
            f'width="{_num(_WEEK_BAR_WIDTH, 2)}" height="{_num(height, 2)}" rx="3">'
            f"<title>{count}</title></rect>"
        )
    label = "; ".join(
        f"semana del {start.day} {timefmt.MONTHS[start.month - 1]}: {count}"
        for start, count in weeks
    )
    return (
        f'<figure class="weekly" role="img" '
        f'aria-label="Nuevos por semana. {html.escape(label)}">'
        f'<svg class="weekly__svg" viewBox="0 0 {_num(width, 2)} {_WEEK_BAR_HEIGHT}" '
        f'width="{_num(width, 2)}" height="{_WEEK_BAR_HEIGHT}" aria-hidden="true" '
        "focusable=\"false\">"
        f'<line class="weekly__base" x1="0" y1="{_num(_WEEK_BAR_HEIGHT, 2)}" '
        f'x2="{_num(width, 2)}" y2="{_num(_WEEK_BAR_HEIGHT, 2)}"/>'
        f'{"".join(bars)}</svg></figure>'
    )
