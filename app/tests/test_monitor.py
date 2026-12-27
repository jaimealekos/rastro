"""Pruebas del módulo `monitor`."""

import asyncio
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from rastro._vendor.webstalker.quiet_hours import QuietHours
from rastro._vendor.notificaciones import handle
from rastro._vendor.notificaciones.channels import ChannelError as MailError
from rastro.config import Config
from rastro.db import (
    SETTING_DEFAULT_REFRESH_HOURS,
    SETTING_HEARTBEAT_AT,
    Database,
    Item,
)
from rastro.egress import DIRECT, Route
from rastro.fetcher import AuthMissing, NetworkError
from rastro.monitor import Monitor, utc_now
from notif_support import FakeChannel as FakeMailer, flush, make_notifier
from rastro.stores import get_store
from rastro.stores.base import Blocked, ParseError, ProductNotFound, Snapshot

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
DIRECTA = Route(DIRECT, None)
SECUNDARIA = Route("secundaria", "socks5://x")


class FakeClock:
    """Reloj controlado por las pruebas."""

    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class ZeroRng(random.Random):
    """`random.Random` sin azar: `random` siempre 0."""

    def random(self) -> float:
        return 0.0


class FakeReader:
    """Lector falso con cola de resultados por url que apunta cada llamada."""

    def __init__(
        self,
        results: dict[str, list[object]] | None = None,
        wait: float = 0.0,
    ) -> None:
        self.results = {url: list(values) for url, values in (results or {}).items()}
        self.calls: list[tuple[str, str, str]] = []
        self.wait = wait

    def read(self, store, url: str, route: str = DIRECT, *, paced: bool = True) -> Snapshot:
        self.calls.append((store.id, url, route))
        result = self.results[url].pop(0)
        if isinstance(result, Exception):
            raise result
        return result  # type: ignore[return-value]

    def wait_time(self, store_id: str, route: str) -> float:
        return self.wait


class HeartbeatReader(FakeReader):
    """Lector que anota el latido de la base en el momento exacto de leer."""

    def __init__(self, db: Database, results: dict[str, list[object]]) -> None:
        super().__init__(results)
        self._db = db
        self.heartbeat_at_read: str | None = None

    def read(self, store, url: str, route: str = DIRECT, *, paced: bool = True) -> Snapshot:
        self.heartbeat_at_read = self._db.get_setting(SETTING_HEARTBEAT_AT)
        return super().read(store, url, route, paced=paced)


class FakeFactory:
    """Adaptador de las pruebas: guarda la vía falsa que se le pasa."""

    def __init__(self, mailer: FakeMailer | None) -> None:
        self.mailer = mailer

    def __call__(self) -> FakeMailer | None:
        return self.mailer


# Escalera y pausa cruzada cortas: las pruebas de retroceso no dependen de los valores por defecto.
_ESCALERA_CORTA = dict(
    backoff_minutes=(60, 120, 240, 480),
    block_cooldown_minutes=30,
    block_cooldown_jitter_minutes=0,
)


def _config_rutas() -> Config:
    return Config(
        **_ESCALERA_CORTA,
        quiet_hours="",
        refresh_jitter_ratio=0.0,
        proxies={"secundaria": "socks5://x"},
    )


def _database(tmp_path: Path) -> Database:
    db = Database(tmp_path / "data" / "test.db")
    db.init()
    return db


def _add(
    db: Database,
    url: str,
    store_id: str = "amazon",
    next_check_at: datetime = NOW,
) -> Item:
    return db.add_item(store_id, url, "Artículo", None, next_check_at, NOW)


def _monitor(
    db: Database,
    config: Config | None = None,
    reader: FakeReader | None = None,
    factory: FakeFactory | None = None,
    clock: FakeClock | None = None,
    rng: random.Random | None = None,
) -> Monitor:
    config = (
        config
        if config is not None
        else Config(**_ESCALERA_CORTA, refresh_jitter_ratio=0.0, quiet_hours="")
    )
    clock = clock if clock is not None else FakeClock()
    source = factory.mailer if factory is not None else None
    notifier, _ = make_notifier(
        db._path.with_name("notificaciones.db"),
        clock=clock,
        tz=ZoneInfo(config.timezone),
        channel=source,
        enabled=source is not None,
    )
    return Monitor(
        db,
        config,
        reader if reader is not None else FakeReader(),
        notifier,
        clock=clock,
        rng=rng if rng is not None else ZeroRng(),
    )


def _tick(monitor: Monitor) -> int:
    """Una pasada del monitor y un ciclo de envío del notificador."""
    attempts = asyncio.run(monitor.tick())
    flush(monitor._notifier, monitor._clock)
    return attempts


def test_utc_now_lleva_zona() -> None:
    ahora = utc_now()
    assert ahora.tzinfo is not None
    assert ahora.utcoffset() == timedelta(0)


def test_tick_lee_guarda_latido_y_programa(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/UNO")
    reader = HeartbeatReader(
        db, {item.url: [Snapshot("Producto", 12345, True, None)]}
    )
    monitor = _monitor(db, reader=reader)

    attempts = _tick(monitor)

    assert attempts == 1
    assert reader.calls == [("amazon", item.url, DIRECT)]
    assert reader.heartbeat_at_read == NOW.isoformat()
    readings = db.readings(item.id)
    assert len(readings) == 1
    assert readings[0].price_cents == 12345
    updated = db.get_item(item.id)
    assert updated.last_price_cents == 12345
    assert updated.next_check_at == NOW + timedelta(hours=24)
    assert db.get_setting(SETTING_HEARTBEAT_AT) == NOW.isoformat()


def test_next_check_lleva_jitter_acotado(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/DOS")
    reader = FakeReader({item.url: [Snapshot("P", 100, True, None)]})
    monitor = _monitor(
        db,
        config=Config(refresh_jitter_ratio=0.1),
        reader=reader,
        rng=random.Random(0),
    )

    _tick(monitor)

    delta = db.get_item(item.id).next_check_at - NOW
    assert timedelta(hours=21.6) <= delta <= timedelta(hours=24)


def test_refresh_hours_del_articulo_manda(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/TRES")
    db.update_item_settings(
        item.id,
        refresh_hours=6,
        alert_below_cents=None,
        alert_above_cents=None,
        alert_any_change=False,
        alias=None,
    )
    reader = FakeReader({item.url: [Snapshot("P", 100, True, None)]})
    monitor = _monitor(db, reader=reader)

    _tick(monitor)

    assert db.get_item(item.id).next_check_at == NOW + timedelta(hours=6)


def test_ajuste_default_refresh_hours_manda(tmp_path: Path) -> None:
    db = _database(tmp_path)
    db.set_setting(SETTING_DEFAULT_REFRESH_HOURS, "12")
    item = _add(db, "https://amazon.es/dp/CUATRO")
    reader = FakeReader({item.url: [Snapshot("P", 100, True, None)]})
    monitor = _monitor(db, reader=reader)

    _tick(monitor)

    assert db.get_item(item.id).next_check_at == NOW + timedelta(hours=12)


def test_articulo_no_vencido_no_se_lee(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(
        db, "https://amazon.es/dp/CINCO", next_check_at=NOW + timedelta(hours=1)
    )
    reader = FakeReader()
    monitor = _monitor(db, reader=reader)

    attempts = _tick(monitor)

    assert attempts == 0
    assert reader.calls == []
    assert db.readings(item.id) == []


def test_blocked_pausa_la_tienda_y_salta_el_resto(tmp_path: Path) -> None:
    db = _database(tmp_path)
    a1 = _add(db, "https://amazon.es/dp/A1", next_check_at=NOW - timedelta(minutes=3))
    a2 = _add(db, "https://amazon.es/dp/A2", next_check_at=NOW - timedelta(minutes=2))
    a3 = _add(db, "https://amazon.es/dp/A3", next_check_at=NOW - timedelta(minutes=1))
    pc = _add(db, "https://pccomponentes.com/x", store_id="pccomponentes")
    reader = FakeReader(
        {
            a1.url: [Blocked("captcha")],
            pc.url: [Snapshot("Portátil", 50000, True, None)],
        }
    )
    monitor = _monitor(db, reader=reader)

    attempts = _tick(monitor)

    assert attempts == 2
    assert reader.calls == [
        ("amazon", a1.url, DIRECT),
        ("pccomponentes", pc.url, DIRECT),
    ]
    state = db.get_store_state("amazon")
    assert state.backoff_step == 1
    assert state.blocked_until == NOW + timedelta(minutes=60)
    mensajes = [e.message for e in db.list_events() if e.level == "warning"]
    assert any(
        "Amazon.es (directa) en pausa hasta 14:00 (escalón 1): captcha" == m
        for m in mensajes
    )
    assert db.get_item(a2.id).next_check_at == a2.next_check_at
    assert db.get_item(a3.id).next_check_at == a3.next_check_at


def test_handle_blocked_escala_y_se_queda_en_el_tope(tmp_path: Path) -> None:
    db = _database(tmp_path)
    monitor = _monitor(db)
    store = get_store("amazon")

    monitor.handle_blocked(store, DIRECTA, Blocked("uno"), NOW)
    state = db.get_store_state("amazon")
    assert state.backoff_step == 1
    assert state.blocked_until == NOW + timedelta(minutes=60)

    monitor.handle_blocked(store, DIRECTA, Blocked("dos"), NOW)
    state = db.get_store_state("amazon")
    assert state.backoff_step == 2
    assert state.blocked_until == NOW + timedelta(minutes=120)

    db.set_store_blocked("amazon", 6, NOW, "previo", NOW)
    monitor.handle_blocked(store, DIRECTA, Blocked("tope"), NOW)
    state = db.get_store_state("amazon")
    assert state.backoff_step == 7
    assert state.blocked_until == NOW + timedelta(minutes=480)


def test_retry_after_alarga_el_primer_escalon(tmp_path: Path) -> None:
    db = _database(tmp_path)
    monitor = _monitor(db)
    error = Blocked("429")
    error.retry_after = "7200"

    monitor.handle_blocked(get_store("amazon"), DIRECTA, error, NOW)

    state = db.get_store_state("amazon")
    assert state.backoff_step == 1
    assert state.blocked_until == NOW + timedelta(hours=2)


def test_retry_after_no_supera_el_ultimo_escalon(tmp_path: Path) -> None:
    db = _database(tmp_path)
    monitor = _monitor(db)
    error = Blocked("429")
    error.retry_after = "999999999"

    monitor.handle_blocked(get_store("amazon"), DIRECTA, error, NOW)

    assert db.get_store_state("amazon").blocked_until == NOW + timedelta(minutes=480)


def test_retry_after_como_fecha_http_alarga_el_escalon(tmp_path: Path) -> None:
    db = _database(tmp_path)
    monitor = _monitor(db)
    error = Blocked("429")
    error.retry_after = "Thu, 01 Jan 2026 13:00:00 GMT"

    monitor.handle_blocked(get_store("amazon"), DIRECTA, error, NOW)

    state = db.get_store_state("amazon")
    assert state.backoff_step == 1
    assert state.blocked_until == NOW + timedelta(hours=1)


def test_retry_after_ilegible_usa_el_escalon_normal(tmp_path: Path) -> None:
    db = _database(tmp_path)
    monitor = _monitor(db)
    error = Blocked("429")
    error.retry_after = "en un rato"

    monitor.handle_blocked(get_store("amazon"), DIRECTA, error, NOW)

    state = db.get_store_state("amazon")
    assert state.backoff_step == 1
    assert state.blocked_until == NOW + timedelta(minutes=60)


def test_lectura_buena_tras_bloqueo_levanta_la_pausa(tmp_path: Path) -> None:
    db = _database(tmp_path)
    monitor = _monitor(db)
    monitor.handle_blocked(get_store("amazon"), DIRECTA, Blocked("captcha"), NOW)

    item = _add(
        db, "https://amazon.es/dp/SIETE", next_check_at=NOW - timedelta(minutes=1)
    )
    reader = FakeReader({item.url: [Snapshot("P", 100, True, None)]})
    monitor = _monitor(
        db, reader=reader, clock=FakeClock(NOW + timedelta(minutes=121))
    )

    _tick(monitor)

    state = db.get_store_state("amazon")
    assert state.backoff_step == 1
    assert state.blocked_until is None
    assert any("vuelve a responder" in e.message for e in db.list_events())


def test_product_not_found_no_repite_el_evento(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/OCHO")
    reader = FakeReader(
        {item.url: [ProductNotFound("no existe"), ProductNotFound("no existe")]}
    )
    clock = FakeClock()
    monitor = _monitor(db, reader=reader, clock=clock)

    _tick(monitor)
    assert db.get_item(item.id).last_error == "no existe"
    clock.now = NOW + timedelta(hours=25)
    _tick(monitor)
    events = [e for e in db.list_events() if e.item_id == item.id]
    assert len([e for e in events if e.message == "no existe"]) == 1


def test_parse_error_registra_error_y_estado_de_tienda(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/PARSE")
    reader = FakeReader({item.url: [ParseError("ficha irreconocible")]})
    monitor = _monitor(db, reader=reader)

    attempts = _tick(monitor)

    assert attempts == 1
    assert db.get_item(item.id).last_error == "ficha irreconocible"
    assert db.get_store_state("amazon").last_error == "ficha irreconocible"
    assert any(
        e.level == "error" and e.message == "ficha irreconocible"
        for e in db.list_events()
    )


def test_excepcion_inesperada_se_registra_y_la_pasada_sigue(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/RARO")
    otro = _add(
        db, "https://amazon.es/dp/RARO-B", next_check_at=NOW - timedelta(minutes=1)
    )
    reader = FakeReader(
        {
            item.url: [ValueError("boom")],
            otro.url: [Snapshot("Otro", 100, True, None)],
        }
    )
    monitor = _monitor(db, reader=reader)

    attempts = _tick(monitor)

    assert attempts == 2
    assert db.get_item(item.id).last_error == "Error inesperado: ValueError('boom')"
    assert any(
        e.level == "error" and "Error inesperado" in e.message
        for e in db.list_events()
    )


def test_tienda_desconocida_se_registra(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://otra.example/p/1", store_id="desconocida")
    reader = FakeReader()
    monitor = _monitor(db, reader=reader)

    attempts = _tick(monitor)

    assert attempts == 0
    assert reader.calls == []
    assert db.get_item(item.id).last_error == "Tienda desconocida: desconocida"
    assert any(
        e.level == "error" and e.message == "Tienda desconocida: desconocida"
        for e in db.list_events()
    )


def test_network_error_programa_el_primer_escalon(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/NUEVE")
    reader = FakeReader({item.url: [NetworkError("sin red")]})
    monitor = _monitor(db, reader=reader)

    _tick(monitor)

    updated = db.get_item(item.id)
    assert updated.last_error == "sin red"
    assert updated.next_check_at == NOW + timedelta(minutes=60)


def test_network_error_no_repite_el_evento(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/RED")
    reader = FakeReader(
        {item.url: [NetworkError("sin red"), NetworkError("sin red")]}
    )
    clock = FakeClock()
    monitor = _monitor(db, reader=reader, clock=clock)

    _tick(monitor)
    clock.now = NOW + timedelta(minutes=31)
    _tick(monitor)

    eventos = [e for e in db.list_events() if e.message == "sin red"]
    assert len(eventos) == 1


def test_eventos_de_cambio_de_stock(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/STOCK")
    reader = FakeReader(
        {
            item.url: [
                Snapshot("Prod", 10000, True, None),
                Snapshot("Prod", 10000, False, None),
                Snapshot("Prod", 10000, True, None),
            ]
        }
    )
    clock = FakeClock()
    monitor = _monitor(db, reader=reader, clock=clock)

    _tick(monitor)
    clock.now = NOW + timedelta(hours=25)
    _tick(monitor)
    clock.now = NOW + timedelta(hours=50)
    _tick(monitor)

    mensajes = [e.message for e in db.list_events() if e.item_id == item.id]
    assert "Prod: sin stock" in mensajes
    assert "Prod: vuelve a haber stock" in mensajes


def test_vuelve_a_leerse_bien_tras_un_error(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/BIEN")
    reader = FakeReader(
        {
            item.url: [
                ProductNotFound("no existe"),
                Snapshot("Prod", 10000, True, None),
            ]
        }
    )
    clock = FakeClock()
    monitor = _monitor(db, reader=reader, clock=clock)

    _tick(monitor)
    clock.now = NOW + timedelta(hours=25)
    _tick(monitor)

    assert db.get_item(item.id).last_error is None
    assert any(
        e.message == "Artículo: vuelve a leerse bien" for e in db.list_events()
    )


def test_alerta_solo_en_el_primer_cruce(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/DIEZ")
    db.update_item_settings(
        item.id,
        refresh_hours=None,
        alert_below_cents=20000,
        alert_above_cents=None,
        alert_any_change=False,
        alias=None,
    )
    reader = FakeReader(
        {
            item.url: [
                Snapshot("Prod", 25000, True, None),
                Snapshot("Prod", 19000, True, None),
                Snapshot("Prod", 18000, True, None),
            ]
        }
    )
    mailer = FakeMailer()
    clock = FakeClock()
    monitor = _monitor(db, reader=reader, factory=FakeFactory(mailer), clock=clock)

    _tick(monitor)
    clock.now = NOW + timedelta(hours=25)
    _tick(monitor)
    clock.now = NOW + timedelta(hours=50)
    _tick(monitor)

    assert len(mailer.sent) == 1
    assert "Prod" in mailer.sent[0][0]
    assert db.get_item(item.id).alert_below_fired is True


def test_alerta_usa_el_alias_como_asunto(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/ALIAS")
    db.update_item_settings(
        item.id,
        refresh_hours=None,
        alert_below_cents=20000,
        alert_above_cents=None,
        alert_any_change=False,
        alias="Mi corto",
    )
    reader = FakeReader({item.url: [Snapshot("Nombre de tienda", 19000, True, None)]})
    mailer = FakeMailer()
    monitor = _monitor(db, reader=reader, factory=FakeFactory(mailer))

    _tick(monitor)

    assert len(mailer.sent) == 1
    subject, body, _html = mailer.sent[0]
    assert subject == "Mi corto ha bajado a 190,00\xa0€"
    assert body.startswith("Mi corto\nProducto: Nombre de tienda\n")


def test_alerta_sin_vias_queda_disparada(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/ONCE")
    db.update_item_settings(
        item.id,
        refresh_hours=None,
        alert_below_cents=20000,
        alert_above_cents=None,
        alert_any_change=False,
        alias=None,
    )
    reader = FakeReader({item.url: [Snapshot("Prod", 19000, True, None)]})
    monitor = _monitor(db, reader=reader, factory=FakeFactory(None))

    _tick(monitor)

    assert db.get_item(item.id).alert_below_fired is True
    assert not any("no está configurado" in e.message for e in db.list_events())


def test_alerta_above_dispara_correo(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/ARRIBA")
    db.update_item_settings(
        item.id,
        refresh_hours=None,
        alert_below_cents=None,
        alert_above_cents=30000,
        alert_any_change=False,
        alias=None,
    )
    reader = FakeReader({item.url: [Snapshot("Prod", 31000, True, None)]})
    mailer = FakeMailer()
    monitor = _monitor(db, reader=reader, factory=FakeFactory(mailer))

    _tick(monitor)

    assert len(mailer.sent) == 1
    assert db.get_item(item.id).alert_above_fired is True


def test_mail_error_no_para_la_pasada_ni_desmarca_la_alerta(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(
        db, "https://amazon.es/dp/DOCE", next_check_at=NOW - timedelta(minutes=2)
    )
    db.update_item_settings(
        item.id,
        refresh_hours=None,
        alert_below_cents=20000,
        alert_above_cents=None,
        alert_any_change=False,
        alias=None,
    )
    otro = _add(
        db, "https://amazon.es/dp/DOCE-B", next_check_at=NOW - timedelta(minutes=1)
    )
    reader = FakeReader(
        {
            item.url: [Snapshot("Prod", 19000, True, None)],
            otro.url: [Snapshot("Otro", 100, True, None)],
        }
    )
    mailer = FakeMailer(error=MailError("smtp caído"))
    monitor = _monitor(db, reader=reader, factory=FakeFactory(mailer))

    attempts = _tick(monitor)

    assert attempts == 2
    assert mailer.attempts == 1
    assert db.get_item(item.id).alert_below_fired is True


def test_cambio_de_precio_avisa_una_vez(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/TRECE")
    reader = FakeReader(
        {
            item.url: [
                Snapshot("Prod", 10000, True, None),
                Snapshot("Prod", 10000, True, None),
                Snapshot("Prod", 9000, True, None),
            ]
        }
    )
    clock = FakeClock()
    monitor = _monitor(db, reader=reader, clock=clock)

    _tick(monitor)
    clock.now = NOW + timedelta(hours=25)
    _tick(monitor)
    clock.now = NOW + timedelta(hours=50)
    _tick(monitor)

    cambios = [e for e in db.list_events() if "→" in e.message]
    assert len(cambios) == 1
    assert "100,00" in cambios[0].message and "90,00" in cambios[0].message
    assert db.get_item(item.id).last_price_cents == 9000


def test_alerta_de_cualquier_cambio_manda_correo(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/CAMBIO")
    db.update_item_settings(
        item.id,
        refresh_hours=None,
        alert_below_cents=None,
        alert_above_cents=None,
        alert_any_change=True,
        alias=None,
    )
    reader = FakeReader(
        {
            item.url: [
                Snapshot("Prod", 10000, True, None),
                Snapshot("Prod", 9000, True, None),
            ]
        }
    )
    mailer = FakeMailer()
    clock = FakeClock()
    monitor = _monitor(db, reader=reader, factory=FakeFactory(mailer), clock=clock)

    _tick(monitor)
    assert mailer.sent == []

    clock.now = NOW + timedelta(hours=25)
    _tick(monitor)

    assert len(mailer.sent) == 1
    assert "ha bajado" in mailer.sent[0][0]


def test_alerta_de_cualquier_cambio_no_avisa_si_el_precio_es_igual(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/CAMBIO-IGUAL")
    db.update_item_settings(
        item.id,
        refresh_hours=None,
        alert_below_cents=None,
        alert_above_cents=None,
        alert_any_change=True,
        alias=None,
    )
    reader = FakeReader(
        {
            item.url: [
                Snapshot("Prod", 10000, True, None),
                Snapshot("Prod", 10000, True, None),
            ]
        }
    )
    mailer = FakeMailer()
    clock = FakeClock()
    monitor = _monitor(db, reader=reader, factory=FakeFactory(mailer), clock=clock)

    _tick(monitor)
    clock.now = NOW + timedelta(hours=25)
    _tick(monitor)

    assert mailer.sent == []


def test_umbral_y_cualquier_cambio_saltan_en_la_misma_lectura(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/UMBRAL-CAMBIO")
    db.update_item_settings(
        item.id,
        refresh_hours=None,
        alert_below_cents=20000,
        alert_above_cents=None,
        alert_any_change=True,
        alias=None,
    )
    reader = FakeReader(
        {
            item.url: [
                Snapshot("Prod", 25000, True, None),
                Snapshot("Prod", 19000, True, None),
            ]
        }
    )
    mailer = FakeMailer()
    clock = FakeClock()
    monitor = _monitor(db, reader=reader, factory=FakeFactory(mailer), clock=clock)

    _tick(monitor)
    assert mailer.sent == []

    clock.now = NOW + timedelta(hours=25)
    _tick(monitor)

    assert len(mailer.sent) == 1
    subject, body, _html = mailer.sent[0]
    assert subject == "2 avisos de Rastro"
    assert body.count("• ") == 2
    assert db.get_item(item.id).alert_below_fired is True


def test_alerta_de_cualquier_cambio_sin_mailer_avisa(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/CAMBIO-SIN-MAIL")
    db.update_item_settings(
        item.id,
        refresh_hours=None,
        alert_below_cents=None,
        alert_above_cents=None,
        alert_any_change=True,
        alias=None,
    )
    reader = FakeReader(
        {
            item.url: [
                Snapshot("Prod", 10000, True, None),
                Snapshot("Prod", 9000, True, None),
            ]
        }
    )
    clock = FakeClock()
    monitor = _monitor(db, reader=reader, factory=FakeFactory(None), clock=clock)

    _tick(monitor)
    clock.now = NOW + timedelta(hours=25)
    _tick(monitor)

    assert not any("no está configurado" in e.message for e in db.list_events())


def test_sin_alert_any_change_no_avisa_del_cambio(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/CAMBIO-APAGADO")
    reader = FakeReader(
        {
            item.url: [
                Snapshot("Prod", 10000, True, None),
                Snapshot("Prod", 9000, True, None),
            ]
        }
    )
    mailer = FakeMailer()
    clock = FakeClock()
    monitor = _monitor(db, reader=reader, factory=FakeFactory(mailer), clock=clock)

    _tick(monitor)
    clock.now = NOW + timedelta(hours=25)
    _tick(monitor)

    assert mailer.sent == []


def test_run_forever_despierta_con_wake(tmp_path: Path) -> None:
    db = _database(tmp_path)
    monitor = _monitor(db, config=Config(loop_interval_seconds=3600))

    async def scenario() -> list[int]:
        calls: list[int] = []

        async def fake_tick() -> int:
            calls.append(1)
            return 0

        monitor.tick = fake_tick  # type: ignore[method-assign]
        task = asyncio.create_task(monitor.run_forever())
        await asyncio.sleep(0.02)
        monitor.wake()
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return calls

    assert len(asyncio.run(scenario())) >= 2


def test_run_forever_sobrevive_a_un_fallo_de_tick(tmp_path: Path) -> None:
    db = _database(tmp_path)
    monitor = _monitor(db, config=Config(loop_interval_seconds=3600))

    async def scenario() -> int:
        calls: list[int] = []

        async def fake_tick() -> int:
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")
            return 0

        monitor.tick = fake_tick  # type: ignore[method-assign]
        task = asyncio.create_task(monitor.run_forever())
        await asyncio.sleep(0.02)
        monitor.wake()
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return len(calls)

    assert asyncio.run(scenario()) >= 2
    assert any(
        "Fallo en la pasada del monitor" in e.message for e in db.list_events()
    )


def test_en_franja_de_silencio_no_lee(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/QUIET")
    reader = FakeReader({item.url: [Snapshot("P", 100, True, None)]})
    noche = datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc)  # 02:00 en Madrid
    monitor = _monitor(
        db,
        config=Config(quiet_hours="01:00-08:00", refresh_jitter_ratio=0.0),
        reader=reader,
        clock=FakeClock(noche),
    )

    assert _tick(monitor) == 0
    assert reader.calls == []
    assert db.get_setting(SETTING_HEARTBEAT_AT) == noche.isoformat()


class ConstRng(random.Random):
    """`random.Random` con `random` constante."""

    def random(self) -> float:
        return 0.5


def test_tras_el_silencio_no_lee_mientras_la_tienda_despierta(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/WAKING", next_check_at=NOW - timedelta(days=1))
    reader = FakeReader({item.url: [Snapshot("P", 100, True, None)]})
    config = Config(
        quiet_hours="00:00-08:00", quiet_wake_spread_minutes=90, refresh_jitter_ratio=0.0
    )
    clock = FakeClock(datetime(2026, 1, 2, 7, 30, tzinfo=timezone.utc))  # 08:30 en Madrid
    monitor = _monitor(db, config=config, reader=reader, clock=clock, rng=ConstRng())

    assert _tick(monitor) == 0
    assert reader.calls == []

    clock.now = datetime(2026, 1, 2, 7, 46, tzinfo=timezone.utc)  # 08:46 en Madrid
    assert _tick(monitor) == 1


def test_lectura_que_vence_en_el_escalonado_se_adelanta_antes_del_silencio(
    tmp_path: Path,
) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/ESCALONADO")
    now = datetime(2026, 1, 2, 7, 30, tzinfo=timezone.utc)  # 08:30 en Madrid
    medianoche = datetime(2026, 1, 2, 23, 0, tzinfo=timezone.utc)  # 00:00 del 3 en Madrid

    ampliada = _monitor(
        db, config=Config(refresh_jitter_ratio=0.0, quiet_wake_spread_minutes=90)
    )
    sin_escalonado = _monitor(
        db, config=Config(refresh_jitter_ratio=0.0, quiet_wake_spread_minutes=0)
    )

    assert ampliada.next_check_for(item, now) < medianoche
    assert sin_escalonado.next_check_for(item, now) == now + timedelta(hours=24)


def test_error_de_red_usa_network_retry_minutes_por_defecto(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/RED")
    reader = FakeReader({item.url: [NetworkError("sin red")]})
    monitor = _monitor(db, config=Config(quiet_hours=""), reader=reader)

    _tick(monitor)

    assert db.get_item(item.id).next_check_at == NOW + timedelta(minutes=60)


def test_dos_rutas_listas_se_reparten(tmp_path: Path) -> None:
    db = _database(tmp_path)
    urls = [f"https://amazon.es/dp/R{i}" for i in range(8)]
    for url in urls:
        _add(db, url)
    reader = FakeReader({url: [Snapshot("P", 100, True, None)] for url in urls})
    monitor = _monitor(
        db, config=_config_rutas(), reader=reader, rng=random.Random(1234)
    )

    _tick(monitor)

    assert {route for _, _, route in reader.calls} == {DIRECT, "secundaria"}


def test_ruta_en_pausa_no_se_usa_y_la_otra_si(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/PAUSA")
    db.set_store_blocked("amazon", 1, NOW + timedelta(hours=1), "captcha", NOW)
    reader = FakeReader({item.url: [Snapshot("P", 100, True, None)]})
    monitor = _monitor(db, config=_config_rutas(), reader=reader)

    assert _tick(monitor) == 1
    assert reader.calls == [("amazon", item.url, "secundaria")]


def test_sin_rutas_listas_no_lee(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/OCUPADA")
    reader = FakeReader({item.url: [Snapshot("P", 100, True, None)]}, wait=10.0)
    monitor = _monitor(db, reader=reader)

    assert _tick(monitor) == 0
    assert reader.calls == []


def test_bloqueo_en_una_ruta_no_pausa_la_otra(tmp_path: Path) -> None:
    db = _database(tmp_path)
    monitor = _monitor(db, config=_config_rutas())
    monitor.handle_blocked(get_store("amazon"), DIRECTA, Blocked("captcha"), NOW)

    assert db.get_store_state("amazon").blocked_until is not None
    assert db.get_store_state("amazon@secundaria").blocked_until is None

    item = _add(db, "https://amazon.es/dp/LIBRE")
    reader = FakeReader({item.url: [Snapshot("P", 100, True, None)]})
    monitor = _monitor(
        db, config=_config_rutas(), reader=reader, rng=random.Random(0)
    )

    assert _tick(monitor) == 1
    assert reader.calls == [("amazon", item.url, "secundaria")]


def test_pausa_cruzada_tras_bloqueo(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/CRUZ")
    otro = _add(
        db, "https://amazon.es/dp/CRUZ-B", next_check_at=NOW + timedelta(seconds=1)
    )
    reader = FakeReader(
        {
            item.url: [Blocked("captcha"), Snapshot("P", 100, True, None)],
            otro.url: [Snapshot("Q", 200, True, None)],
        }
    )
    clock = FakeClock()
    monitor = _monitor(
        db, config=_config_rutas(), reader=reader, clock=clock, rng=ZeroRng()
    )

    assert _tick(monitor) == 1
    assert reader.calls == [("amazon", item.url, DIRECT)]
    assert db.get_item(item.id).next_check_at == NOW + timedelta(minutes=30)

    clock.now = NOW + timedelta(minutes=1)
    assert _tick(monitor) == 0
    assert reader.calls == [("amazon", item.url, DIRECT)]

    clock.now = NOW + timedelta(minutes=31)
    _tick(monitor)
    assert {route for _, _, route in reader.calls[1:]} == {"secundaria"}


def test_next_check_nunca_supera_el_intervalo_ni_cae_en_silencio(
    tmp_path: Path,
) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/NEXT")
    config = Config(refresh_jitter_ratio=0.1, quiet_hours="01:00-08:00")
    quiet = QuietHours.parse("01:00-08:00")
    tz = ZoneInfo("Europe/Madrid")

    for seed in range(50):
        monitor = _monitor(db, config=config, rng=random.Random(seed))
        target = monitor.next_check_for(item, NOW)
        assert target <= NOW + timedelta(hours=24)
        assert quiet is not None and not quiet.contains(target.astimezone(tz))


def test_pausa_recortada_al_intervalo(tmp_path: Path) -> None:
    db = _database(tmp_path)
    monitor = _monitor(db, config=Config(default_refresh_hours=1, quiet_hours=""))

    monitor.handle_blocked(get_store("amazon"), DIRECTA, Blocked("captcha"), NOW)

    state = db.get_store_state("amazon")
    assert state.backoff_step == 1
    assert state.blocked_until == NOW + timedelta(hours=1)


def test_evento_de_pausa_pinta_la_hora_de_fin_y_la_ruta(tmp_path: Path) -> None:
    db = _database(tmp_path)
    monitor = _monitor(db)
    at = datetime(2026, 1, 1, 22, 30, tzinfo=timezone.utc)  # 23:30 en Madrid

    monitor.handle_blocked(get_store("amazon"), DIRECTA, Blocked("captcha"), at)

    assert db.get_store_state("amazon").blocked_until == at + timedelta(minutes=60)
    mensajes = [e.message for e in db.list_events() if e.level == "warning"]
    assert any(
        "Amazon.es (directa) en pausa hasta 02/01 00:30 (escalón 1): captcha" == m
        for m in mensajes
    )


def test_segundo_bloqueo_dentro_de_la_memoria_sube_de_escalon(
    tmp_path: Path,
) -> None:
    db = _database(tmp_path)
    monitor = _monitor(db)

    monitor.handle_blocked(get_store("amazon"), DIRECTA, Blocked("uno"), NOW)
    db.set_store_ok("amazon", NOW + timedelta(minutes=1))
    intermedio = db.get_store_state("amazon")
    assert intermedio.backoff_step == 1
    assert intermedio.blocked_until is None

    monitor.handle_blocked(
        get_store("amazon"), DIRECTA, Blocked("dos"), NOW + timedelta(minutes=2)
    )

    assert db.get_store_state("amazon").backoff_step == 2


AUCTION_URL = "https://www.todocoleccion.net/lote/tintin"


def _add_auction(db: Database, ends_at: datetime) -> Item:
    """Artículo no vencido con el fin de subasta ya fijado."""
    item = _add(db, AUCTION_URL, next_check_at=NOW + timedelta(days=1))
    db.set_item_auction(item.id, ends_at)
    return item


def test_lectura_guarda_y_borra_el_fin_de_subasta(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, AUCTION_URL)
    ends_at = NOW + timedelta(hours=3)
    reader = FakeReader(
        {
            item.url: [
                Snapshot("Subasta", 100, True, None, auction_ends_at=ends_at),
                Snapshot("Sin subasta", 100, True, None),
            ]
        }
    )
    clock = FakeClock()
    monitor = _monitor(db, reader=reader, clock=clock)

    _tick(monitor)
    assert db.get_item(item.id).auction_ends_at == ends_at

    clock.now = NOW + timedelta(hours=25)
    _tick(monitor)
    assert db.get_item(item.id).auction_ends_at is None


def test_aviso_de_subasta_solo_dentro_del_plazo(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add_auction(db, NOW + timedelta(hours=4))
    mailer = FakeMailer()
    clock = FakeClock()
    monitor = _monitor(db, factory=FakeFactory(mailer), clock=clock)

    _tick(monitor)  # a 4 h: fuera de las 3 h de antelación
    assert mailer.sent == []

    clock.now = NOW + timedelta(hours=1, minutes=1)  # a 2 h 59 min
    _tick(monitor)
    assert len(mailer.sent) == 1

    clock.now = NOW + timedelta(hours=1, minutes=2)
    _tick(monitor)
    assert len(mailer.sent) == 1


def test_fin_de_subasta_pasado_se_marca_sin_correo(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add_auction(db, NOW - timedelta(hours=1))
    mailer = FakeMailer()
    monitor = _monitor(db, factory=FakeFactory(mailer))

    _tick(monitor)

    assert mailer.sent == []
    assert db.get_item(item.id).auction_alert_sent is True


def test_subasta_relanzada_vuelve_a_avisar(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add_auction(db, NOW + timedelta(hours=1))
    second_end = NOW + timedelta(minutes=30)
    reader = FakeReader(
        {
            item.url: [
                Snapshot("Subasta", 100, True, None, auction_ends_at=second_end)
            ]
        }
    )
    mailer = FakeMailer()
    monitor = _monitor(db, reader=reader, factory=FakeFactory(mailer))

    _tick(monitor)  # avisa del primer fin
    assert len(mailer.sent) == 1
    assert db.get_item(item.id).auction_alert_sent is True

    # La subasta se relanza: una lectura nueva trae otra fecha y rearma el aviso.
    db.postpone_item(item.id, NOW)
    _tick(monitor)
    assert db.get_item(item.id).auction_ends_at == second_end
    assert db.get_item(item.id).auction_alert_sent is False

    _tick(monitor)
    assert len(mailer.sent) == 2


def test_aviso_de_subasta_sin_vias_se_marca_sin_avisar_de_correo(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add_auction(db, NOW + timedelta(hours=1))
    monitor = _monitor(db, factory=FakeFactory(None))

    _tick(monitor)

    assert db.get_item(item.id).auction_alert_sent is True
    assert not any("no está configurado" in e.message for e in db.list_events())


def test_aviso_de_subasta_sin_vias_marca_cada_subasta_una_vez(tmp_path: Path) -> None:
    db = _database(tmp_path)
    ends_at = NOW + timedelta(hours=1)
    first = _add(db, AUCTION_URL, next_check_at=NOW + timedelta(days=1))
    db.set_item_auction(first.id, ends_at)
    second = _add(db, AUCTION_URL + "?dos", next_check_at=NOW + timedelta(days=1))
    db.set_item_auction(second.id, ends_at)
    monitor = _monitor(db, factory=FakeFactory(None))

    _tick(monitor)

    assert db.get_item(first.id).auction_alert_sent is True
    assert db.get_item(second.id).auction_alert_sent is True
    assert not any("no está configurado" in e.message for e in db.list_events())


def test_error_smtp_en_aviso_de_subasta_ya_queda_marcado(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add_auction(db, NOW + timedelta(hours=1))
    mailer = FakeMailer(error=MailError("smtp caído"))
    monitor = _monitor(db, factory=FakeFactory(mailer))

    _tick(monitor)

    assert mailer.attempts == 1
    assert db.get_item(item.id).auction_alert_sent is True


def test_next_check_se_acorta_al_fin_de_subasta(tmp_path: Path) -> None:
    db = _database(tmp_path)
    ends_at = NOW + timedelta(hours=3)
    _add_auction(db, ends_at)
    monitor = _monitor(db)

    target = monitor.next_check_for(db.list_items()[0], NOW)

    assert target == ends_at + timedelta(hours=1)
    assert target <= ends_at + timedelta(hours=1)


def test_auth_missing_registra_el_mensaje_sin_error_inesperado(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://www.ebay.es/itm/1", store_id="ebay")
    message = "Falta el token de Discogs: ponlo en Ajustes"
    reader = FakeReader({item.url: [AuthMissing(message)]})
    monitor = _monitor(db, reader=reader)

    attempts = _tick(monitor)

    assert attempts == 1
    assert db.get_item(item.id).last_error == message
    assert db.get_store_state("ebay").last_error == message
    events = db.list_events()
    assert any(e.level == "error" and e.message == message for e in events)
    assert not any("Error inesperado" in e.message for e in events)


# --- revisión previa (paquete A) --------------------------------------------


def test_run_forever_sigue_si_falla_registrar_el_evento_de_error(
    tmp_path: Path, caplog,
) -> None:
    db = _database(tmp_path)
    monitor = _monitor(db, config=Config(loop_interval_seconds=3600))

    class FakeWatcher:
        def __init__(self) -> None:
            self.calls = 0

        async def tick(self) -> int:
            self.calls += 1
            raise RuntimeError("búsquedas rotas")

    watcher = FakeWatcher()
    monitor._watcher = watcher

    tick_calls: list[int] = []

    async def fake_tick() -> int:
        tick_calls.append(1)
        raise RuntimeError("precios rotos")

    monitor.tick = fake_tick  # type: ignore[method-assign]

    def failing_event(*args, **kwargs) -> None:
        raise RuntimeError("base caída al registrar")

    monitor._event = failing_event  # type: ignore[method-assign]

    async def scenario() -> None:
        task = asyncio.create_task(monitor.run_forever())
        await asyncio.sleep(0.02)
        monitor.wake()
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with caplog.at_level("ERROR"):
        asyncio.run(scenario())

    assert len(tick_calls) >= 2
    assert watcher.calls >= 2
    assert "No se pudo registrar el fallo de la pasada del monitor" in caplog.text
    assert "No se pudo registrar el fallo de la pasada de búsquedas" in caplog.text


def test_excepcion_al_tratar_la_lectura_aisla_el_articulo(
    tmp_path: Path,
) -> None:
    db = _database(tmp_path)
    first = _add(db, "https://amazon.es/dp/TRATO-A", next_check_at=NOW - timedelta(minutes=1))
    second = _add(db, "https://amazon.es/dp/TRATO-B")
    reader = FakeReader(
        {
            first.url: [Snapshot("Uno", 100, True, None)],
            second.url: [Snapshot("Dos", 200, True, None)],
        }
    )
    monitor = _monitor(db, reader=reader)
    original = monitor._handle_snapshot

    async def flaky(item, store, route, route_state, snapshot, t):
        if item.id == first.id:
            raise RuntimeError("trato roto")
        await original(item, store, route, route_state, snapshot, t)

    monitor._handle_snapshot = flaky  # type: ignore[method-assign]

    attempts = _tick(monitor)

    assert attempts == 2
    updated = db.get_item(first.id)
    assert updated.last_error == "Error inesperado: RuntimeError('trato roto')"
    assert updated.next_check_at == NOW + timedelta(hours=24)
    assert any(
        event.level == "error" and event.item_id == first.id
        for event in db.list_events()
    )
    assert len(db.readings(second.id)) == 1


def test_articulo_borrado_durante_la_lectura_se_salta_sin_evento(
    tmp_path: Path,
) -> None:
    db = _database(tmp_path)
    first = _add(db, "https://amazon.es/dp/BORRADO-A")
    second = _add(db, "https://amazon.es/dp/BORRADO-B")

    class DeletingReader(FakeReader):
        def __init__(self, item_id: int, results) -> None:
            super().__init__(results)
            self._item_id = item_id

        def read(self, store, url: str, route: str = DIRECT, *, paced: bool = True):
            snapshot = super().read(store, url, route, paced=paced)
            db.delete_item(self._item_id)
            return snapshot

    reader = DeletingReader(
        first.id,
        {
            first.url: [Snapshot("Uno", 100, True, None)],
            second.url: [Snapshot("Dos", 200, True, None)],
        },
    )
    monitor = _monitor(db, reader=reader)

    attempts = _tick(monitor)

    assert attempts == 2
    assert db.get_item(first.id) is None
    assert not any(event.item_id == first.id for event in db.list_events())
    assert len(db.readings(second.id)) == 1


def test_bloqueo_con_el_articulo_borrado_pausa_la_tienda(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/BORRADO-C")

    class BlockingReader(FakeReader):
        def read(self, store, url: str, route: str = DIRECT, *, paced: bool = True):
            db.delete_item(item.id)
            raise Blocked("captcha")

    monitor = _monitor(db, reader=BlockingReader({}))

    _tick(monitor)

    assert monitor.guard.in_cooldown(item.store_id, NOW + timedelta(minutes=1))


def test_tras_leer_usa_los_ajustes_nuevos_del_articulo(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/AJUSTES-NUEVOS")

    class MutatingReader(FakeReader):
        def read(self, store, url: str, route: str = DIRECT, *, paced: bool = True):
            snapshot = super().read(store, url, route, paced=paced)
            db.update_item_settings(
                item.id,
                refresh_hours=6,
                alert_below_cents=20000,
                alert_above_cents=None,
                alert_any_change=False,
                alias="Corto",
            )
            return snapshot

    reader = MutatingReader(
        {item.url: [Snapshot("Nombre de tienda", 19000, True, None)]}
    )
    mailer = FakeMailer()
    monitor = _monitor(db, reader=reader, factory=FakeFactory(mailer))

    _tick(monitor)

    assert len(mailer.sent) == 1
    subject, body, _html = mailer.sent[0]
    assert subject == "Corto ha bajado a 190,00\xa0€"
    assert body.startswith("Corto\nProducto: Nombre de tienda\n")
    updated = db.get_item(item.id)
    assert updated.next_check_at == NOW + timedelta(hours=6)


def test_tras_leer_respeta_el_fired_actual_del_articulo(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/FIRED-NUEVO")
    db.update_item_settings(
        item.id,
        refresh_hours=None,
        alert_below_cents=20000,
        alert_above_cents=None,
        alert_any_change=False,
        alias=None,
    )

    class FiringReader(FakeReader):
        def read(self, store, url: str, route: str = DIRECT, *, paced: bool = True):
            snapshot = super().read(store, url, route, paced=paced)
            db.set_alert_fired(item.id, below=True)
            return snapshot

    reader = FiringReader({item.url: [Snapshot("Producto", 19000, True, None)]})
    mailer = FakeMailer()
    monitor = _monitor(db, reader=reader, factory=FakeFactory(mailer))

    _tick(monitor)

    assert mailer.sent == []
    assert db.get_item(item.id).alert_below_fired is True


def test_aviso_de_subasta_sale_en_la_franja_de_silencio(tmp_path: Path) -> None:
    db = _database(tmp_path)
    noche = datetime(2026, 1, 1, 1, 30, tzinfo=timezone.utc)  # 02:30 en Madrid
    item = _add(db, AUCTION_URL, next_check_at=noche + timedelta(days=1))
    db.set_item_auction(item.id, noche + timedelta(hours=1))
    reader = FakeReader()
    mailer = FakeMailer()
    monitor = _monitor(
        db,
        config=Config(quiet_hours="01:00-08:00", refresh_jitter_ratio=0.0),
        reader=reader,
        factory=FakeFactory(mailer),
        clock=FakeClock(noche),
    )

    status, payload = handle(
        monitor._notifier,
        "POST",
        "/preferences",
        {
            "quiet": {
                "on": True,
                "from": "23:00",
                "to": "08:00",
                "urgent_passes": True,
            }
        },
    )
    assert status == 200, payload

    assert _tick(monitor) == 0
    assert reader.calls == []
    assert len(mailer.sent) == 1
    assert db.get_item(item.id).auction_alert_sent is True


def test_next_check_no_supera_now_mas_intervalo_en_utc_con_cambio_de_hora(
    tmp_path: Path,
) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/HORA")
    config = Config(refresh_jitter_ratio=0.0, quiet_hours="", default_refresh_hours=24)
    monitor = _monitor(db, config=config)
    madrid = ZoneInfo("Europe/Madrid")
    for now in (
        datetime(2026, 10, 25, 0, 30, tzinfo=madrid),
        datetime(2026, 3, 29, 0, 30, tzinfo=madrid),
    ):
        limit = now.astimezone(timezone.utc) + timedelta(hours=24)
        target = monitor.next_check_for(item, now)
        assert target.astimezone(timezone.utc) <= limit
    fall_back = datetime(2026, 10, 25, 0, 30, tzinfo=madrid)
    assert monitor.next_check_for(item, fall_back).astimezone(timezone.utc) == (
        fall_back.astimezone(timezone.utc) + timedelta(hours=24)
    )


def test_aviso_de_subasta_caido_lo_reintenta_la_libreria(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add_auction(db, NOW + timedelta(hours=1))
    mailer = FakeMailer(error=MailError("smtp caído"))
    clock = FakeClock()
    monitor = _monitor(db, factory=FakeFactory(mailer), clock=clock)

    _tick(monitor)
    assert mailer.attempts == 1
    assert db.get_item(item.id).auction_alert_sent is True

    mailer.error = None
    clock.now = NOW + timedelta(minutes=2)
    _tick(monitor)
    assert mailer.attempts == 2
    assert len(mailer.sent) == 1
    assert "La subasta de" in mailer.sent[0][0]

    clock.now = NOW + timedelta(minutes=5)
    _tick(monitor)
    assert len(mailer.sent) == 1


def _alerta_con_correo_caido(tmp_path: Path):
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/REINTENTO")
    _umbral(db, item.id, 20000)
    clock = FakeClock()
    mailer = FakeMailer(error=MailError("smtp caído"))
    reader = FakeReader({item.url: [Snapshot("Prod", 19000, True, None)]})
    monitor = _monitor(db, reader=reader, factory=FakeFactory(mailer), clock=clock)
    _tick(monitor)
    assert mailer.attempts == 1
    return db, item, clock, mailer, monitor


def _umbral(db: Database, item_id: int, below: int | None) -> None:
    db.update_item_settings(
        item_id,
        refresh_hours=None,
        alert_below_cents=below,
        alert_above_cents=None,
        alert_any_change=False,
        alias=None,
    )


def test_alerta_con_smtp_caido_se_marca_y_la_libreria_reintenta(tmp_path: Path) -> None:
    db, item, clock, mailer, monitor = _alerta_con_correo_caido(tmp_path)
    assert db.get_item(item.id).alert_below_fired is True

    mailer.error = None
    clock.now += timedelta(minutes=2)
    _tick(monitor)
    assert mailer.attempts == 2
    assert len(mailer.sent) == 1
    assert db.get_item(item.id).alert_below_fired is True

    clock.now += timedelta(hours=25)
    _tick(monitor)
    assert len(mailer.sent) == 1


def test_aviso_de_precio_guarda_los_campos_del_contrato(tmp_path: Path) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/CAMPOS")
    _umbral(db, item.id, 20000)
    reader = FakeReader({item.url: [Snapshot("Prod", 19000, True, None)]})
    mailer = FakeMailer()
    monitor = _monitor(db, reader=reader, factory=FakeFactory(mailer))

    asyncio.run(monitor.tick())

    deliveries = monitor._notifier._store.list_pending_deliveries("email")
    assert len(deliveries) == 1
    notice = deliveries[0].notice
    assert (notice.level, notice.kind, notice.url) == (
        "normal",
        "price",
        item.url,
    )
    flush(monitor._notifier, monitor._clock)
    assert len(mailer.sent) == 1


def test_aviso_de_subasta_campos_y_corte_tras_notify(
    tmp_path: Path, monkeypatch
) -> None:
    db = _database(tmp_path)
    ends_at = NOW + timedelta(hours=1)
    item = _add_auction(db, ends_at)
    mailer = FakeMailer()
    clock = FakeClock()
    monitor = _monitor(db, factory=FakeFactory(mailer), clock=clock)
    original = db.mark_auction_alert_sent
    calls = {"n": 0}

    def flaky(item_id: int) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("corte")
        original(item_id)

    monkeypatch.setattr(db, "mark_auction_alert_sent", flaky)
    with pytest.raises(RuntimeError, match="corte"):
        asyncio.run(monitor.tick())
    assert db.get_item(item.id).auction_alert_sent is False

    deliveries = monitor._notifier._store.list_pending_deliveries("email")
    assert len(deliveries) == 1
    delivery = deliveries[0]
    assert delivery.notice.kind == "auction"
    assert delivery.notice.level == "urgent"
    assert delivery.expires_at == ends_at
    key = f"auction:{item.url}:{ends_at.isoformat()}"
    assert monitor._notifier._store.find_notice_by_dedupe(key) is not None

    _tick(monitor)
    assert db.get_item(item.id).auction_alert_sent is True
    assert len(mailer.sent) == 1


def _rompe_notify(monitor: Monitor, monkeypatch) -> None:
    def roto(*_args, **_kwargs):
        raise OSError("disco lleno")

    monkeypatch.setattr(monitor._notifier, "notify", roto)


def test_si_no_se_puede_crear_el_aviso_de_subasta_se_leen_los_precios(
    tmp_path: Path, monkeypatch
) -> None:
    db = _database(tmp_path)
    subasta = _add_auction(db, NOW + timedelta(hours=1))
    url = "https://amazon.es/dp/LECTURA"
    item = _add(db, url)
    reader = FakeReader({url: [Snapshot("Prod", 10000, True, None)]})
    mailer = FakeMailer()
    monitor = _monitor(db, reader=reader, factory=FakeFactory(mailer))
    with monkeypatch.context() as patch:
        _rompe_notify(monitor, patch)
        asyncio.run(monitor.tick())
    assert db.get_item(item.id).last_price_cents == 10000
    assert db.get_item(subasta.id).auction_alert_sent is False
    _tick(monitor)
    assert len(mailer.sent) == 1


def test_si_no_se_puede_crear_el_aviso_de_precio_sale_en_la_siguiente_lectura(
    tmp_path: Path, monkeypatch
) -> None:
    db = _database(tmp_path)
    url = "https://amazon.es/dp/UMBRAL"
    item = _add(db, url)
    _umbral(db, item.id, 20000)
    reader = FakeReader({url: [Snapshot("Prod", 10000, True, None)] * 2})
    mailer = FakeMailer()
    clock = FakeClock()
    monitor = _monitor(db, reader=reader, factory=FakeFactory(mailer), clock=clock)
    with monkeypatch.context() as patch:
        _rompe_notify(monitor, patch)
        asyncio.run(monitor.tick())
    saved = db.get_item(item.id)
    assert (saved.last_price_cents, saved.last_error) == (10000, None)
    assert saved.alert_below_fired is False
    clock.now = saved.next_check_at + timedelta(minutes=1)
    _tick(monitor)
    assert len(mailer.sent) == 1


def test_umbral_avisado_no_se_repite_si_falla_el_aviso_de_cambio(
    tmp_path: Path, monkeypatch
) -> None:
    db = _database(tmp_path)
    item = _add(db, "https://amazon.es/dp/DOS")
    db.update_item_settings(
        item.id,
        refresh_hours=None,
        alert_below_cents=20000,
        alert_above_cents=None,
        alert_any_change=True,
        alias=None,
    )
    reader = FakeReader({item.url: [Snapshot("Prod", 25000, True, None)]})
    monitor = _monitor(db, reader=reader, factory=FakeFactory(FakeMailer()))
    _tick(monitor)
    original = monitor._notifier.notify
    calls = []

    def second_fails(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise RuntimeError("disco lleno")
        return original(*args, **kwargs)

    monkeypatch.setattr(monitor._notifier, "notify", second_fails)
    current = db.get_item(item.id)
    asyncio.run(
        monitor._send_alerts(
            current, get_store("amazon"), Snapshot("Prod", 19000, True, None), monitor._clock()
        )
    )
    assert len(calls) == 2
    assert db.get_item(item.id).alert_below_fired is True


def test_paso_de_correo_fallido_no_gasta_el_umbral(tmp_path: Path) -> None:
    db = _database(tmp_path)
    db.set_setting("smtp_user", "yo@ejemplo.es")
    db.set_setting("smtp_app_password", "clave")
    item = _add(db, "https://amazon.es/dp/RETIENE")
    db.update_item_settings(
        item.id,
        refresh_hours=None,
        alert_below_cents=20000,
        alert_above_cents=None,
        alert_any_change=False,
        alias=None,
    )
    reader = FakeReader({item.url: [Snapshot("Prod", 19000, True, None)]})
    _tick(_monitor(db, reader=reader, factory=FakeFactory(None)))
    assert db.get_item(item.id).alert_below_fired is False
