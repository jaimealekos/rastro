"""Pruebas de la guardia compartida de rutas, retroceso y pausa cruzada."""

import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from rastro.config import Config
from rastro.db import Database
from rastro.egress import DIRECT, Route
from rastro.guard import StoreGuard
from rastro.stores.base import Blocked

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
DIRECTA = Route(DIRECT, None)
SECUNDARIA = Route("secundaria", "socks5://x")


class ZeroRng(random.Random):
    """`random.Random` sin azar: `random` siempre 0."""

    def random(self) -> float:
        return 0.0


class FakeReader:
    """Lector mínimo: solo responde al hueco por ruta que consulta la guardia."""

    def __init__(self, wait: float = 0.0) -> None:
        self.wait = wait

    def wait_time(self, store_id: str, route: str) -> float:
        return self.wait


class Events:
    """Recoge los eventos que emite la guardia."""

    def __init__(self) -> None:
        self.items: list[tuple[str, str, datetime]] = []

    def __call__(self, level, message, at, store_id=None, item_id=None) -> None:
        self.items.append((level, message, at))


def _config(**kwargs) -> Config:
    base = dict(
        refresh_jitter_ratio=0.0,
        backoff_minutes=(60, 120, 240, 480),
        quiet_hours="",
        block_cooldown_minutes=30,
        block_cooldown_jitter_minutes=0,
    )
    base.update(kwargs)
    return Config(**base)


def _guard(tmp_path: Path, config: Config | None = None, reader=None, events=None):
    db = Database(tmp_path / "data" / "test.db")
    db.init()
    guard = StoreGuard(
        db,
        config if config is not None else _config(),
        reader if reader is not None else FakeReader(),
        lambda: NOW,
        ZeroRng(),
        ZoneInfo("Europe/Madrid"),
        events if events is not None else Events(),
    )
    return db, guard


def test_pick_route_devuelve_ruta_libre(tmp_path: Path) -> None:
    db, guard = _guard(tmp_path)

    picked = guard.pick_route("amazon", NOW)

    assert picked is not None
    route, state = picked
    assert route == DIRECTA
    assert state.backoff_step == 0
    assert not guard.in_cooldown("amazon", NOW)


def test_pick_route_none_si_no_hay_hueco(tmp_path: Path) -> None:
    db, guard = _guard(tmp_path, reader=FakeReader(wait=10.0))

    assert guard.pick_route("amazon", NOW) is None


def test_pick_route_none_si_la_ruta_esta_bloqueada(tmp_path: Path) -> None:
    db, guard = _guard(tmp_path)
    db.set_store_blocked("amazon", 1, NOW + timedelta(hours=1), "captcha", NOW)

    assert guard.pick_route("amazon", NOW) is None


def test_pausa_cruzada_tras_bloqueo(tmp_path: Path) -> None:
    db, guard = _guard(tmp_path)
    events = Events()
    guard._event = events  # type: ignore[attr-defined]

    cooldown_end = guard.handle_blocked("Amazon.es", "amazon", DIRECTA, Blocked("captcha"), NOW)

    assert cooldown_end == NOW + timedelta(minutes=30)
    assert guard.in_cooldown("amazon", NOW)
    assert not guard.in_cooldown("amazon", NOW + timedelta(minutes=31))
    state = db.get_store_state("amazon")
    assert state.backoff_step == 1
    assert state.blocked_until == NOW + timedelta(minutes=60)
    assert any("en pausa hasta 14:00 (escalón 1): captcha" in m for _, m, _ in events.items)


def test_mark_ok_levanta_la_pausa_y_avisa(tmp_path: Path) -> None:
    db, guard = _guard(tmp_path)
    events = Events()
    guard._event = events  # type: ignore[attr-defined]
    guard.handle_blocked("Amazon.es", "amazon", DIRECTA, Blocked("captcha"), NOW)
    route_state = db.get_store_state("amazon")
    events.items.clear()

    guard.mark_ok("Amazon.es", "amazon", DIRECTA, route_state, NOW + timedelta(minutes=61))

    assert db.get_store_state("amazon").blocked_until is None
    assert any("vuelve a responder" in m for _, m, _ in events.items)


def test_bloqueo_en_una_ruta_no_pausa_la_otra(tmp_path: Path) -> None:
    db, guard = _guard(tmp_path, config=_config(proxies={"secundaria": "socks5://x"}))

    guard.handle_blocked("Amazon.es", "amazon", DIRECTA, Blocked("captcha"), NOW)

    assert db.get_store_state("amazon").blocked_until is not None
    assert db.get_store_state("amazon@secundaria").blocked_until is None
    picked = guard.pick_route("amazon", NOW)
    assert picked is not None and picked[0] == SECUNDARIA


class FixedRng(random.Random):
    """`random.Random` con `random` constante."""

    def __init__(self, value: float) -> None:
        super().__init__()
        self.value = value

    def random(self) -> float:
        return self.value


MADRID = ZoneInfo("Europe/Madrid")


def _local(day: int, hour: int, minute: int) -> datetime:
    return datetime(2026, 1, day, hour, minute, tzinfo=MADRID)


def _guard_with_rng(tmp_path: Path, rng: random.Random, config: Config, reader=None):
    db = Database(tmp_path / "data" / "test.db")
    db.init()
    guard = StoreGuard(
        db, config, reader if reader is not None else FakeReader(), lambda: NOW,
        rng, MADRID, Events(),
    )
    return db, guard


def _recover(db: Database, guard: StoreGuard, route: Route, at: datetime) -> None:
    """Bloquea la ruta y la hace acertar después, como la pasada que la recupera."""
    db.set_store_blocked(
        "amazon" if route == DIRECTA else "amazon@secundaria", 1, at, "captcha", at
    )
    state = db.get_store_state("amazon" if route == DIRECTA else "amazon@secundaria")
    guard.mark_ok("Amazon.es", "amazon", route, state, at)


def test_convalecencia_la_ruta_descansa_tras_un_bloqueo(tmp_path: Path) -> None:
    config = _config(
        recovery_rest_minutes=60,
        recovery_rest_jitter_minutes=30,
        proxies={"secundaria": "socks5://x"},
    )
    db, guard = _guard_with_rng(tmp_path, FixedRng(0.5), config)
    _recover(db, guard, DIRECTA, NOW)

    # Descanso: 60 + 0,5 * 30 = 75 min.
    for _ in range(10):
        picked = guard.pick_route("amazon", NOW + timedelta(minutes=74))
        assert picked is not None and picked[0] == SECUNDARIA
    routes = {guard.pick_route("amazon", NOW + timedelta(minutes=76))[0] for _ in range(30)}
    assert DIRECTA in routes


def test_convalecencia_sin_otra_ruta_no_hay_ruta_en_descanso(tmp_path: Path) -> None:
    db, guard = _guard_with_rng(tmp_path, FixedRng(0.0), _config(recovery_rest_minutes=60))
    _recover(db, guard, DIRECTA, NOW)

    assert guard.pick_route("amazon", NOW + timedelta(minutes=59)) is None
    assert guard.pick_route("amazon", NOW + timedelta(minutes=61)) is not None


def test_acierto_sin_bloqueo_previo_no_descansa(tmp_path: Path) -> None:
    db, guard = _guard_with_rng(tmp_path, FixedRng(0.0), _config(recovery_rest_minutes=60))
    db.set_store_error("amazon", "fallo de análisis")
    state = db.get_store_state("amazon")

    guard.mark_ok("Amazon.es", "amazon", DIRECTA, state, NOW)

    assert guard.pick_route("amazon", NOW) is not None


def _quiet_config(**kwargs) -> Config:
    return _config(quiet_hours="00:00-08:00", quiet_wake_spread_minutes=90, **kwargs)


def test_waking_escalona_al_salir_del_silencio(tmp_path: Path) -> None:
    _, guard = _guard_with_rng(tmp_path, FixedRng(0.5), _quiet_config())

    # Despertar: 08:00 + 0,5 * 90 = 08:45.
    assert guard.waking("amazon", _local(2, 8, 30))
    assert not guard.waking("amazon", _local(2, 8, 46))


def test_waking_falso_dentro_de_la_franja_y_sin_franja(tmp_path: Path) -> None:
    _, guard = _guard_with_rng(tmp_path, FixedRng(0.5), _quiet_config())
    assert not guard.waking("amazon", _local(2, 3, 0))

    _, sin_franja = _guard_with_rng(tmp_path / "otra", FixedRng(0.5), _config())
    assert not sin_franja.waking("amazon", _local(2, 8, 1))


def test_waking_cada_tienda_sortea_por_separado(tmp_path: Path) -> None:
    class SeqRng(FixedRng):
        def __init__(self) -> None:
            super().__init__(0.0)
            self.values = iter([0.0, 1.0])

        def random(self) -> float:
            return next(self.values)

    _, guard = _guard_with_rng(tmp_path, SeqRng(), _quiet_config())

    assert not guard.waking("amazon", _local(2, 8, 1))
    assert guard.waking("pccomponentes", _local(2, 8, 1))
    # El sorteo ya guardado no se repite.
    assert not guard.waking("amazon", _local(2, 8, 2))
    assert guard.waking("pccomponentes", _local(2, 9, 29))
    assert not guard.waking("pccomponentes", _local(2, 9, 31))


def test_waking_se_vuelve_a_sortear_al_dia_siguiente(tmp_path: Path) -> None:
    class SeqRng(FixedRng):
        def __init__(self) -> None:
            super().__init__(0.0)
            self.values = iter([0.0, 1.0])

        def random(self) -> float:
            return next(self.values)

    _, guard = _guard_with_rng(tmp_path, SeqRng(), _quiet_config())

    assert not guard.waking("amazon", _local(2, 8, 1))
    assert guard.waking("amazon", _local(3, 9, 0))


def test_rutas_en_vivo_se_consultan_en_cada_eleccion(tmp_path: Path) -> None:
    db = Database(tmp_path / "data" / "test.db")
    db.init()
    tunel = Route("tunel", "socks5h://127.0.0.1:18080")
    activas: list[Route] = [tunel]
    guard = StoreGuard(
        db,
        _config(),
        FakeReader(),
        lambda: NOW,
        ZeroRng(),
        ZoneInfo("Europe/Madrid"),
        Events(),
        routes=lambda: tuple(activas),
    )

    picked = guard.pick_route("amazon", NOW)
    assert picked is not None and picked[0] == tunel

    activas.clear()
    assert guard.pick_route("amazon", NOW) is None
