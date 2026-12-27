"""Pruebas del módulo `egress`."""

from datetime import datetime, timedelta, timezone

import pytest

from rastro.config import Config
from rastro.db import StoreState
from rastro.egress import DIRECT, Route, merged_state, routes_from, state_key

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def test_direct_se_llama_directa() -> None:
    assert DIRECT == "directa"


def test_routes_from_sin_proxies_solo_directa() -> None:
    assert routes_from(Config()) == (Route(DIRECT, None),)


def test_routes_from_ordena_por_nombre() -> None:
    config = Config(proxies={"zeta": "socks5://z", "alfa": "http://a"})
    assert routes_from(config) == (
        Route(DIRECT, None),
        Route("alfa", "http://a"),
        Route("zeta", "socks5://z"),
    )


def test_state_key_solo_distingue_fuera_de_la_directa() -> None:
    assert state_key("amazon", DIRECT) == "amazon"
    assert state_key("amazon", "secundaria") == "amazon@secundaria"


def test_merged_state_vacio_lanza() -> None:
    with pytest.raises(ValueError):
        merged_state("amazon", [], NOW)


def test_merged_state_con_una_ruta_en_pausa_no_esta_en_pausa() -> None:
    directa = StoreState("amazon", 0, None, NOW - timedelta(hours=2), None, None)
    proxeada = StoreState(
        "amazon@secundaria",
        3,
        NOW + timedelta(hours=1),
        NOW - timedelta(minutes=5),
        "captcha",
        NOW,
    )

    merged = merged_state("amazon", [directa, proxeada], NOW)

    assert merged.store_id == "amazon"
    assert merged.blocked_until is None
    assert merged.backoff_step == 0
    assert merged.last_error == "captcha"
    assert merged.last_ok_at == NOW - timedelta(minutes=5)
    assert merged.last_block_at == NOW


def test_merged_state_sin_pausa_toma_el_primer_error_en_orden() -> None:
    directa = StoreState("amazon", 0, None, None, "primero", NOW)
    proxeada = StoreState("amazon@secundaria", 0, None, None, "segundo", NOW)

    assert merged_state("amazon", [directa, proxeada], NOW).last_error == "primero"
    assert merged_state("amazon", [proxeada, directa], NOW).last_error == "segundo"


def test_merged_state_con_todas_en_pausa_usa_la_mas_temprana() -> None:
    directa = StoreState(
        "amazon", 2, NOW + timedelta(hours=3), NOW - timedelta(hours=1), "uno", NOW
    )
    proxeada = StoreState(
        "amazon@secundaria",
        1,
        NOW + timedelta(hours=1),
        NOW - timedelta(minutes=30),
        "dos",
        NOW - timedelta(minutes=10),
    )

    merged = merged_state("amazon", [directa, proxeada], NOW)

    assert merged.store_id == "amazon"
    assert merged.blocked_until == NOW + timedelta(hours=1)
    assert merged.backoff_step == 2
    assert merged.last_error == "dos"
    assert merged.last_ok_at == NOW - timedelta(minutes=30)
    assert merged.last_block_at == NOW
