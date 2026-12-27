"""Pruebas del módulo `timefmt`."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from rastro.timefmt import (
    day_month,
    day_month_short_year,
    day_month_time,
    day_month_year,
    date_time,
    hour_minute,
    hour_minute_second,
    local,
    relative_future,
    relative_past,
)

MADRID = ZoneInfo("Europe/Madrid")
UTC = timezone.utc

# 2026-03-03T08:12Z = 09:12 en Madrid.
SPRING = datetime(2026, 3, 3, 8, 12, tzinfo=UTC)
# 2026-09-30T12:05:12Z = 14:05:12 en Madrid (UTC+2).
AUTUMN = datetime(2026, 9, 30, 12, 5, 12, tzinfo=UTC)


def _offset(base: datetime, **kwargs: float) -> datetime:
    return base + timedelta(**kwargs)


# --- local ----------------------------------------------------------------


def test_local_converts_zone() -> None:
    assert local(SPRING, MADRID) == datetime(2026, 3, 3, 9, 12, tzinfo=MADRID)


# --- formatos -------------------------------------------------------------


def test_day_month() -> None:
    assert day_month(SPRING, MADRID) == "3 mar"


def test_day_month_year() -> None:
    assert day_month_year(SPRING, MADRID) == "3 mar 2026"


def test_day_month_short_year() -> None:
    assert day_month_short_year(SPRING, MADRID) == "3 mar 26"


def test_day_month_time() -> None:
    assert day_month_time(SPRING, MADRID) == "3 mar 09:12"


def test_date_time() -> None:
    assert date_time(SPRING, MADRID) == "3 mar 2026, 09:12"


def test_hour_minute() -> None:
    assert hour_minute(SPRING, MADRID) == "09:12"


def test_hour_minute_second_cambio_de_hora() -> None:
    assert hour_minute_second(AUTUMN, MADRID) == "14:05:12"


# --- relative_past --------------------------------------------------------


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        ({"seconds": -30}, "ahora mismo"),
        ({"seconds": 5}, "ahora mismo"),
        ({"minutes": -59}, "hace 59 min"),
        ({"hours": -3, "minutes": -10}, "hace 3 h"),
        ({"hours": -47}, "hace 47 h"),
        ({"hours": -49}, "hace 2 días"),
    ],
)
def test_relative_past(delta: dict[str, float], expected: str) -> None:
    now = datetime(2026, 9, 30, 12, tzinfo=UTC)
    assert relative_past(_offset(now, **delta), now) == expected


# --- relative_future ------------------------------------------------------


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        ({"hours": -1}, "ahora"),
        ({"seconds": 30}, "en menos de 1 min"),
        ({"minutes": 20, "seconds": 10}, "en 21 min"),
        ({"hours": 20, "minutes": 30}, "en 21 h"),
        ({"hours": 50}, "en 3 días"),
    ],
)
def test_relative_future(delta: dict[str, float], expected: str) -> None:
    now = datetime(2026, 9, 30, 12, tzinfo=UTC)
    assert relative_future(_offset(now, **delta), now) == expected


# --- sin zona -------------------------------------------------------------


NAIVE = datetime(2026, 3, 3, 8, 12)
AWARE = datetime(2026, 3, 3, 8, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    "call",
    [
        lambda: local(NAIVE, MADRID),
        lambda: day_month(NAIVE, MADRID),
        lambda: day_month_year(NAIVE, MADRID),
        lambda: day_month_short_year(NAIVE, MADRID),
        lambda: day_month_time(NAIVE, MADRID),
        lambda: date_time(NAIVE, MADRID),
        lambda: hour_minute(NAIVE, MADRID),
        lambda: hour_minute_second(NAIVE, MADRID),
        lambda: relative_past(NAIVE, AWARE),
        lambda: relative_future(NAIVE, AWARE),
    ],
)
def test_fecha_sin_zona(call) -> None:
    with pytest.raises(ValueError, match="Fecha sin zona horaria"):
        call()


def test_relative_past_ahora_sin_zona() -> None:
    with pytest.raises(ValueError, match="Fecha sin zona horaria"):
        relative_past(AWARE, NAIVE)
