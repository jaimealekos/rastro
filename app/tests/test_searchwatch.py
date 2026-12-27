"""Pruebas del vigilante de búsquedas: pasadas, filtros, avisos y pausas."""

import asyncio
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from rastro._vendor.notificaciones import handle
from rastro._vendor.notificaciones.channels import ChannelError as MailError
from rastro.config import Config
from rastro.db import Database
from rastro.egress import DIRECT, Route
from rastro.fetcher import NetworkError
from rastro.guard import StoreGuard
from rastro.searchmail import compose_results_notification
from rastro.searchwatch import (
    NOTIFY_PER_PASS,
    SETTING_SEARCH_DIGEST_HOUR,
    SETTING_SEARCH_NOTIFY_MODE,
    SearchWatcher,
    effective_digest_hour,
    normalize_notify_mode,
)
from notif_support import FakeChannel as FakeMailer, flush, make_notifier
from rastro.searches import get_source
from rastro.searches.base import Listing, SearchPage, SearchQuery
from rastro.stores.base import Blocked

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
TZ = ZoneInfo("Europe/Madrid")


class FakeClock:
    """Reloj controlado por las pruebas."""

    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class ZeroRng(random.Random):
    """`random.Random` sin azar: `random` siempre 0 y `choice`, la primera opción."""

    def random(self) -> float:
        return 0.0

    def choice(self, seq):
        return seq[0]


class Events:
    """Recoge los eventos que emite la guardia."""

    def __init__(self) -> None:
        self.items: list[tuple[str, str]] = []

    def __call__(self, level, message, at, store_id=None, item_id=None) -> None:
        self.items.append((level, message))


class SearchReader:
    """Lector falso: devuelve las páginas (o excepciones) en orden y apunta las llamadas."""

    def __init__(self, pages: list[object], wait: float = 0.0) -> None:
        self.pages = list(pages)
        self.calls: list[tuple[str, str, str | None, str, bool]] = []
        self.wait = wait

    def search(
        self,
        source,
        query: SearchQuery,
        cursor: str | None,
        route: str = DIRECT,
        *,
        paced: bool = True,
    ) -> SearchPage:
        self.calls.append((source.id, query.text, cursor, route, paced))
        result = self.pages.pop(0)
        if isinstance(result, Exception):
            raise result
        return result  # type: ignore[return-value]

    def wait_time(self, store_id: str, route: str) -> float:
        return self.wait


def _page(
    listings: list[Listing] | tuple = (),
    next_cursor: str | None = None,
    no_results: bool = False,
) -> SearchPage:
    return SearchPage(
        listings=tuple(listings), next_cursor=next_cursor, no_results=no_results
    )


def _listing(
    listing_id: str,
    title: str = "Artículo",
    price_cents: int | None = 1000,
    *,
    seller: str | None = None,
    is_auction: bool = False,
    auction_ends_at: datetime | None = None,
    listed_at: datetime | None = None,
    numeric_id: int | None = None,
    image_url: str | None = None,
) -> Listing:
    return Listing(
        listing_id=str(listing_id),
        title=title,
        url=f"https://tienda/{listing_id}",
        price_cents=price_cents,
        image_url=image_url,
        seller=seller,
        is_auction=is_auction,
        auction_ends_at=auction_ends_at,
        listed_at=listed_at,
        numeric_id=numeric_id,
    )


# Escalera corta: las pruebas de retroceso no dependen de los valores por defecto.
_ESCALERA_CORTA = dict(backoff_minutes=(60, 120, 240, 480))


def _setup(
    tmp_path: Path,
    reader: SearchReader,
    *,
    config: Config | None = None,
    mailer: FakeMailer | None = None,
    clock: FakeClock | None = None,
) -> tuple[Database, SearchWatcher, FakeMailer, StoreGuard]:
    db = Database(tmp_path / "data" / "test.db")
    db.init()
    if config is None:
        config = Config(**_ESCALERA_CORTA, quiet_hours="", refresh_jitter_ratio=0.0)
    clock = clock if clock is not None else FakeClock(NOW)
    rng = ZeroRng()
    notifier, channel = make_notifier(
        db._path.with_name("notificaciones.db"),
        clock=clock,
        tz=TZ,
        channel=mailer,
        db=db,
        enabled=mailer is not None,
    )
    guard = StoreGuard(db, config, reader, clock, rng, TZ, Events())
    watcher = SearchWatcher(db, config, reader, guard, notifier, clock, rng, TZ)
    return db, watcher, channel, guard


def _tick(watcher: SearchWatcher) -> int:
    """Una pasada del vigilante y un ciclo de envío del notificador."""
    requests = asyncio.run(watcher.tick())
    flush(watcher._notifier, watcher._clock)
    return requests


def _prefs(notifier, body: dict) -> None:
    status, payload = handle(notifier, "POST", "/preferences", body)
    assert status == 200, payload


def _add_search(
    db: Database,
    source_id: str = "todocoleccion",
    text: str = "tintin",
    *,
    refresh_hours: int | None = None,
    next_check_at: datetime = NOW,
    suppress_relists: bool = False,
):
    return db.add_search(
        source_id,
        text,
        min_price_cents=None,
        max_price_cents=None,
        category=None,
        excluded_words="",
        refresh_hours=refresh_hours,
        next_check_at=next_check_at,
        now=NOW,
        suppress_relists=suppress_relists,
    )


def test_primera_pasada_guarda_sin_correo_y_la_segunda_avisa(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader(
        [
            _page([_listing(1), _listing(2), _listing(3)]),
            _page([_listing(4), _listing(5)]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, mailer=mailer, clock=clock)
    db.set_setting(SETTING_SEARCH_NOTIFY_MODE, NOTIFY_PER_PASS)
    search = _add_search(db, refresh_hours=1)

    _tick(watcher)

    assert mailer.sent == []
    assert db.seen_listing_ids(search.id) == {"1", "2", "3"}
    assert db.get_search(search.id).baseline_at is not None
    assert [r for r in db.pending_notifications() if r.search_id == search.id] == []

    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)

    assert len(mailer.sent) == 1
    assert "2 nuevos" in mailer.sent[0][0]
    assert [r for r in db.pending_notifications() if r.search_id == search.id] == []


def test_descarta_la_pasada_si_el_texto_cambia_durante_la_busqueda(tmp_path: Path) -> None:
    reader = SearchReader([_page([_listing(1)])])
    db, watcher, _factory, _guard = _setup(tmp_path, reader)
    search = _add_search(db, refresh_hours=1)
    original_search = reader.search

    def changing_search(source, query, cursor, route=DIRECT, *, paced=True):
        db.update_search(
            search.id,
            query_text="asterix",
            min_price_cents=None,
            max_price_cents=None,
            category=None,
            excluded_words="",
            refresh_hours=1,
            now=NOW,
        )
        return original_search(source, query, cursor, route, paced=paced)

    reader.search = changing_search  # type: ignore[method-assign]

    _tick(watcher)

    assert db.list_search_results(search.id) == []
    assert db.get_search(search.id).baseline_at is None


def test_filtros_guardados_durante_la_pasada_valen_para_ella(tmp_path: Path) -> None:
    reader = SearchReader([_page([_listing(1)]), _page([_listing(2, title="Copia")])])
    clock = FakeClock(NOW)
    db, watcher, _factory, _guard = _setup(tmp_path, reader, clock=clock)
    search = _add_search(db, refresh_hours=1)
    _tick(watcher)
    original_search = reader.search

    def excluding_search(source, query, cursor, route=DIRECT, *, paced=True):
        db.update_search(
            search.id,
            query_text=search.query_text,
            min_price_cents=None,
            max_price_cents=None,
            category=None,
            excluded_words="copia",
            refresh_hours=1,
            now=clock.now,
        )
        return original_search(source, query, cursor, route, paced=paced)

    reader.search = excluding_search  # type: ignore[method-assign]
    clock.now = NOW + timedelta(hours=2)

    _tick(watcher)

    assert db.seen_listing_ids(search.id) == {"1", "2"}
    assert [r.listing_id for r in db.list_search_results(search.id)] == ["1"]


def test_paginacion_pide_la_siguiente_si_hay_cursor(tmp_path: Path) -> None:
    reader = SearchReader(
        [
            _page([_listing(1)], next_cursor="c1"),
            _page([_listing(2)], next_cursor=None),
        ]
    )
    db, watcher, factory, guard = _setup(tmp_path, reader)
    _add_search(db)

    requests = _tick(watcher)

    assert requests == 2
    assert [call[2] for call in reader.calls] == [None, "c1"]


def test_paginacion_para_al_ver_un_id_visto(tmp_path: Path) -> None:
    reader = SearchReader(
        [
            _page([_listing(1)]),
            _page([_listing(1), _listing(2)], next_cursor="c1"),
            _page([_listing(3)]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, clock=clock)
    search = _add_search(db, refresh_hours=1)

    _tick(watcher)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)

    assert len(reader.calls) == 2
    assert db.seen_listing_ids(search.id) == {"1", "2"}


def test_sin_orden_por_fecha_no_para_en_un_id_visto(tmp_path: Path, monkeypatch) -> None:
    reader = SearchReader(
        [
            _page([_listing(1)]),
            _page([_listing(1), _listing(2)], next_cursor="c1"),
            _page([_listing(3)]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, clock=clock)
    search = _add_search(db, refresh_hours=1)
    source = get_source(search.source_id)
    monkeypatch.setattr(source, "newest_first", False, raising=False)

    _tick(watcher)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)

    assert len(reader.calls) == 3
    assert db.seen_listing_ids(search.id) == {"1", "2", "3"}


def test_tope_de_paginas(tmp_path: Path) -> None:
    reader = SearchReader(
        [
            _page([_listing(1)], next_cursor="c1"),
            _page([_listing(2)], next_cursor="c2"),
            _page([_listing(3)], next_cursor="c3"),
            _page([_listing(4)], next_cursor=None),
        ]
    )
    db, watcher, factory, guard = _setup(tmp_path, reader)
    _add_search(db)

    requests = _tick(watcher)

    assert requests == 3
    assert len(reader.calls) == 3


def test_filtros_descartan_sin_aviso(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader(
        [
            _page([_listing(1)]),
            _page(
                [
                    _listing(2, title="Caro", price_cents=999999),
                    _listing(3, title="Réplica de reloj"),
                    _listing(4, title="Normal", seller="malo"),
                ]
            ),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, mailer=mailer, clock=clock)
    search = db.add_search(
        "todocoleccion",
        "tintin",
        min_price_cents=None,
        max_price_cents=10000,
        category=None,
        excluded_words="replica",
        refresh_hours=1,
        next_check_at=NOW,
        now=NOW,
    )

    _tick(watcher)
    db.add_blocked_seller("todocoleccion", "malo", search.id, NOW)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)

    assert mailer.sent == []
    assert db.seen_listing_ids(search.id) == {"1", "2", "3", "4"}
    assert [r for r in db.pending_notifications() if r.search_id == search.id] == []


def test_resubido_se_marca_en_el_correo(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader(
        [
            _page([_listing("a1", title="Reloj Omega", price_cents=10000)]),
            _page([_listing("b2", title="RELOJ ÓMEGA", price_cents=10000)]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, mailer=mailer, clock=clock)
    db.set_setting(SETTING_SEARCH_NOTIFY_MODE, NOTIFY_PER_PASS)
    search = _add_search(db, refresh_hours=1)

    _tick(watcher)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)

    assert len(mailer.sent) == 1
    assert "resubido" in mailer.sent[0][2]
    assert [r for r in db.pending_notifications() if r.search_id == search.id] == []


def test_suppress_relists_no_avisa_pero_marca(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader(
        [
            _page([_listing("a1", title="Reloj Omega", price_cents=10000)]),
            _page([_listing("b2", title="RELOJ ÓMEGA", price_cents=10000)]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, mailer=mailer, clock=clock)
    db.set_setting(SETTING_SEARCH_NOTIFY_MODE, NOTIFY_PER_PASS)
    search = _add_search(db, refresh_hours=1, suppress_relists=True)

    _tick(watcher)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)

    assert mailer.sent == []
    assert [r for r in db.pending_notifications() if r.search_id == search.id] == []


def test_suppress_relists_omite_reaparecidos_en_correo_inmediato(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader(
        [
            _page([_listing("10", title="Base", numeric_id=10)]),
            _page([_listing("5", title="Viejo", numeric_id=5)]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, mailer=mailer, clock=clock)
    db.set_setting(SETTING_SEARCH_NOTIFY_MODE, NOTIFY_PER_PASS)
    search = _add_search(db, refresh_hours=1, suppress_relists=True)

    _tick(watcher)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)

    assert mailer.sent == []
    assert [r for r in db.pending_notifications() if r.search_id == search.id] == []


def test_reaparecido_sale_en_el_correo_sin_suppress_relists(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader(
        [
            _page([_listing("10", title="Base", numeric_id=10)]),
            _page([_listing("5", title="Viejo", numeric_id=5)]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, mailer=mailer, clock=clock)
    db.set_setting(SETTING_SEARCH_NOTIFY_MODE, NOTIFY_PER_PASS)
    search = _add_search(db, refresh_hours=1)

    _tick(watcher)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)

    assert len(mailer.sent) == 1
    assert "Viejo" in mailer.sent[0][2]
    assert [r for r in db.pending_notifications() if r.search_id == search.id] == []


def test_resubido_no_marca_dentro_de_la_misma_pasada(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader(
        [
            _page([_listing("a1", title="Base", price_cents=1000)]),
            _page(
                [
                    _listing("b1", title="Reloj Omega", price_cents=10000),
                    _listing("b2", title="RELOJ ÓMEGA", price_cents=10000),
                ]
            ),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, mailer=mailer, clock=clock)
    db.set_setting(SETTING_SEARCH_NOTIFY_MODE, NOTIFY_PER_PASS)
    _add_search(db, refresh_hours=1)

    _tick(watcher)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)

    assert len(mailer.sent) == 1
    assert ">Resubido</span>" not in mailer.sent[0][2]


def test_reaparece_por_id_numerico(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader(
        [
            _page([_listing("10", numeric_id=10), _listing("20", numeric_id=20)]),
            _page([_listing("5", title="Viejo", numeric_id=5)]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, mailer=mailer, clock=clock)
    db.set_setting(SETTING_SEARCH_NOTIFY_MODE, NOTIFY_PER_PASS)
    _add_search(db, refresh_hours=1)

    _tick(watcher)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)

    assert "Anuncio antiguo que reaparece" in mailer.sent[0][2]


def test_reaparece_con_id_igual_al_maximo_de_la_base(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader(
        [
            _page([_listing("10", numeric_id=10), _listing("20", numeric_id=20)]),
            _page([_listing("otro", title="Viejo", numeric_id=20)]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, mailer=mailer, clock=clock)
    db.set_setting(SETTING_SEARCH_NOTIFY_MODE, NOTIFY_PER_PASS)
    _add_search(db, refresh_hours=1)

    _tick(watcher)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)

    assert "Anuncio antiguo que reaparece" in mailer.sent[0][2]


def test_no_reaparece_si_la_fecha_iguala_el_inicio_de_la_base(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader(
        [
            _page([_listing("a", title="Uno")]),
            _page([_listing("b", title="Dos", listed_at=NOW)]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, mailer=mailer, clock=clock)
    db.set_setting(SETTING_SEARCH_NOTIFY_MODE, NOTIFY_PER_PASS)
    _add_search(db, refresh_hours=1)

    _tick(watcher)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)

    assert len(mailer.sent) == 1
    assert "Anuncio antiguo que reaparece" not in mailer.sent[0][2]


def test_reaparece_por_fecha_en_wallapop(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader(
        [
            _page([_listing("a", title="Uno")]),
            _page([_listing("b", title="Dos", listed_at=NOW - timedelta(days=5))]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, mailer=mailer, clock=clock)
    db.set_setting(SETTING_SEARCH_NOTIFY_MODE, NOTIFY_PER_PASS)
    _add_search(db, source_id="wallapop", refresh_hours=1)

    _tick(watcher)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)

    assert "Anuncio antiguo que reaparece" in mailer.sent[0][2]


def test_aviso_de_vacio_una_vez_y_rearme(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader(
        [
            _page([_listing(1)]),
            _page(no_results=True),
            _page(no_results=True),
            _page(no_results=True),
            _page(no_results=True),
            _page([_listing(2)]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, mailer=mailer, clock=clock)
    search = _add_search(db, refresh_hours=1)

    _tick(watcher)
    for _ in range(3):
        clock.now += timedelta(hours=2)
        _tick(watcher)

    assert len(mailer.sent) == 1
    assert db.get_search(search.id).empty_streak == 3
    assert db.get_search(search.id).empty_alert_sent is True

    clock.now += timedelta(hours=2)
    _tick(watcher)
    assert len(mailer.sent) == 1

    clock.now += timedelta(hours=2)
    _tick(watcher)
    assert db.get_search(search.id).empty_alert_sent is False


def test_aviso_de_vacio_sin_vias_se_marca_tras_notify(tmp_path: Path) -> None:
    reader = SearchReader(
        [
            _page([_listing(1)]),
            _page(no_results=True),
            _page(no_results=True),
            _page(no_results=True),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, clock=clock)
    search = _add_search(db, refresh_hours=1)

    _tick(watcher)
    for _ in range(3):
        clock.now += timedelta(hours=2)
        _tick(watcher)

    assert db.get_search(search.id).empty_alert_sent is True
    assert any(event.level == "warning" for event in db.list_events())


def test_blocked_pausa_la_ruta_y_la_busqueda_y_pausa_cruzada(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader([Blocked("captcha"), _page([_listing("w1")])])
    clock = FakeClock(NOW)
    config = Config(
        **_ESCALERA_CORTA,
        quiet_hours="",
        refresh_jitter_ratio=0.0,
        block_cooldown_minutes=30,
        block_cooldown_jitter_minutes=0,
        proxies={"secundaria": "socks5://x"},
    )
    db, watcher, factory, guard = _setup(
        tmp_path, reader, config=config, mailer=mailer, clock=clock
    )
    a = _add_search(db, text="a")
    b = _add_search(db, text="b")
    c = _add_search(db, source_id="wallapop", text="c")

    requests = _tick(watcher)

    # «a» se bloquea en la ruta directa; «b» se salta pese a estar la 2.ª ruta libre
    assert requests == 2
    assert reader.calls == [
        ("todocoleccion", "a", None, DIRECT, True),
        ("wallapop", "c", None, DIRECT, True),
    ]
    assert all(call[1] != "b" for call in reader.calls)
    assert db.get_search(a.id).next_check_at == NOW + timedelta(minutes=30)
    assert db.get_store_state("todocoleccion").blocked_until == NOW + timedelta(minutes=60)
    assert guard.in_cooldown("todocoleccion", NOW)
    free = guard.pick_route("todocoleccion", NOW)
    assert free is not None and free[0].name == "secundaria"

    clock.now = NOW + timedelta(minutes=1)
    assert _tick(watcher) == 0
    assert len(reader.calls) == 2
    assert b.id != a.id


def test_effective_digest_hour_sin_ajuste_usa_el_toml(tmp_path: Path) -> None:
    db = Database(tmp_path / "data" / "test.db")
    db.init()

    assert effective_digest_hour(db, Config(search_digest_hour="08:15")) == "08:15"


def test_effective_digest_hour_usa_el_ajuste_valido(tmp_path: Path) -> None:
    db = Database(tmp_path / "data" / "test.db")
    db.init()
    db.set_setting(SETTING_SEARCH_DIGEST_HOUR, "21:30")

    assert effective_digest_hour(db, Config(search_digest_hour="08:15")) == "21:30"


def test_effective_digest_hour_ignora_un_ajuste_invalido(tmp_path: Path) -> None:
    db = Database(tmp_path / "data" / "test.db")
    db.init()
    db.set_setting(SETTING_SEARCH_DIGEST_HOUR, "basura")

    assert effective_digest_hour(db, Config(search_digest_hour="08:15")) == "08:15"


def test_resumen_diario_de_la_libreria_respeta_la_hora(tmp_path: Path) -> None:
    mailer = FakeMailer()
    clock = FakeClock(datetime(2026, 1, 1, 7, 0, tzinfo=timezone.utc))  # 08:00 Madrid
    db, watcher, _channel, _guard = _setup(
        tmp_path, SearchReader([]), mailer=mailer, clock=clock
    )
    _prefs(
        watcher._notifier,
        {"rhythm": {"email": {"info": "daily"}}, "digest_time": "09:00"},
    )
    search = _add_search(db, next_check_at=datetime(2026, 2, 1, tzinfo=timezone.utc))
    _add_relist(db, search.id, "r1")

    _tick(watcher)
    assert mailer.sent == []

    clock.now = datetime(2026, 1, 1, 8, 1, tzinfo=timezone.utc)  # 09:01 Madrid
    _tick(watcher)
    assert len(mailer.sent) == 1
    assert "1 nuevos" in mailer.sent[0][0]


def test_resumen_en_silencio_se_retiene_hasta_salir(tmp_path: Path) -> None:
    mailer = FakeMailer()
    clock = FakeClock(datetime(2026, 1, 1, 1, 59, tzinfo=timezone.utc))  # 02:59 Madrid
    db, watcher, _channel, _guard = _setup(
        tmp_path,
        SearchReader([]),
        config=Config(quiet_hours="00:00-08:00", refresh_jitter_ratio=0.0),
        mailer=mailer,
        clock=clock,
    )
    _prefs(
        watcher._notifier,
        {
            "rhythm": {"email": {"info": "daily"}},
            "digest_time": "03:00",
            "quiet": {
                "on": True,
                "from": "00:00",
                "to": "08:00",
                "urgent_passes": True,
            },
        },
    )
    search = _add_search(db, next_check_at=datetime(2026, 2, 1, tzinfo=timezone.utc))
    _add_relist(db, search.id, "r1")

    assert _tick(watcher) == 0
    assert mailer.sent == []

    clock.now = datetime(2026, 1, 1, 7, 1, tzinfo=timezone.utc)  # 08:01 Madrid
    _tick(watcher)
    assert len(mailer.sent) == 1


def test_sin_preferencias_los_resultados_salen_al_momento(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader(
        [
            _page([_listing("a1")]),
            _page([_listing("b1")]),
            _page([_listing("a2")]),
            _page([_listing("b2")]),
        ]
    )
    clock = FakeClock(datetime(2026, 1, 1, 6, 0, tzinfo=timezone.utc))
    db, watcher, _channel, _guard = _setup(
        tmp_path, reader, mailer=mailer, clock=clock
    )
    first = _add_search(db, text="uno", refresh_hours=1, next_check_at=clock.now)
    second = _add_search(db, text="dos", refresh_hours=1, next_check_at=clock.now)

    _tick(watcher)
    assert mailer.sent == []

    clock.now += timedelta(hours=2)
    _tick(watcher)
    assert len(mailer.sent) == 1
    assert "2 nuevos en 2 búsquedas" in mailer.sent[0][0]
    assert db.pending_notifications() == []
    assert db.get_search(first.id) is not None
    assert db.get_search(second.id) is not None


def test_normalize_notify_mode_desconocido_es_diario() -> None:
    assert normalize_notify_mode("xyz") == "daily"
    assert normalize_notify_mode(None) == "daily"
    assert normalize_notify_mode("per_pass") == "per_pass"


def test_resultados_ya_avisados_no_se_repiten(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader(
        [
            _page([_listing(1)]),
            _page([_listing(2)]),
            _page([_listing(2)]),
        ]
    )
    clock = FakeClock(datetime(2026, 1, 1, 7, 0, tzinfo=timezone.utc))
    db, watcher, _channel, _guard = _setup(
        tmp_path, reader, mailer=mailer, clock=clock
    )
    search = _add_search(db, refresh_hours=1, next_check_at=clock.now)

    _tick(watcher)
    clock.now += timedelta(hours=2)
    _tick(watcher)
    assert len(mailer.sent) == 1
    assert "1 nuevos" in mailer.sent[0][0]

    clock.now += timedelta(hours=2)
    _tick(watcher)
    assert len(mailer.sent) == 1
    assert len([r for r in db.pending_notifications() if r.search_id == search.id]) == 0


def test_resultados_marcados_aunque_falle_el_correo(tmp_path: Path) -> None:
    mailer = FakeMailer(error=MailError("smtp caído"))
    reader = SearchReader([_page([_listing(1)]), _page([_listing(2)])])
    clock = FakeClock(datetime(2026, 1, 1, 7, 0, tzinfo=timezone.utc))
    db, watcher, _channel, _guard = _setup(
        tmp_path, reader, mailer=mailer, clock=clock
    )
    search = _add_search(db, refresh_hours=1, next_check_at=clock.now)

    _tick(watcher)
    clock.now += timedelta(hours=2)
    _tick(watcher)

    assert mailer.attempts == 1
    assert [r for r in db.pending_notifications() if r.search_id == search.id] == []


def test_franja_de_silencio_no_pide_nada(tmp_path: Path) -> None:
    reader = SearchReader([_page([_listing(1)])])
    clock = FakeClock(datetime(2026, 1, 1, 2, 0, tzinfo=timezone.utc))
    db, watcher, factory, guard = _setup(
        tmp_path,
        reader,
        clock=clock,
        config=Config(quiet_hours="01:00-08:00", refresh_jitter_ratio=0.0),
    )
    _add_search(db)

    assert _tick(watcher) == 0
    assert reader.calls == []


class HalfRng(ZeroRng):
    """`random.Random` con `random` constante 0,5."""

    def random(self) -> float:
        return 0.5


def test_tras_el_silencio_no_pide_mientras_la_tienda_despierta(tmp_path: Path) -> None:
    reader = SearchReader([_page([_listing(1)])])
    db = Database(tmp_path / "data" / "test.db")
    db.init()
    config = Config(
        quiet_hours="00:00-08:00", quiet_wake_spread_minutes=90, refresh_jitter_ratio=0.0
    )
    clock = FakeClock(datetime(2026, 1, 2, 7, 30, tzinfo=timezone.utc))  # 08:30 en Madrid
    rng = HalfRng()
    guard = StoreGuard(db, config, reader, clock, rng, TZ, Events())
    notifier, _channel = make_notifier(
        db._path.with_name("notificaciones.db"),
        clock=clock,
        tz=TZ,
        db=db,
        enabled=False,
    )
    watcher = SearchWatcher(db, config, reader, guard, notifier, clock, rng, TZ)
    _add_search(db, next_check_at=NOW - timedelta(days=1))

    assert _tick(watcher) == 0
    assert reader.calls == []

    clock.now = datetime(2026, 1, 2, 7, 46, tzinfo=timezone.utc)  # 08:46 en Madrid
    assert _tick(watcher) == 1


def test_error_de_red_usa_network_retry_minutes_por_defecto(tmp_path: Path) -> None:
    reader = SearchReader([NetworkError("sin red")])
    config = Config(quiet_hours="", refresh_jitter_ratio=0.0)
    db, watcher, factory, guard = _setup(tmp_path, reader, config=config)
    search = _add_search(db)

    _tick(watcher)

    assert db.get_search(search.id).next_check_at == NOW + timedelta(minutes=60)


def test_error_de_red_aplaza_con_el_primer_escalon(tmp_path: Path) -> None:
    mailer = FakeMailer()
    reader = SearchReader([NetworkError("sin red")])
    db, watcher, factory, guard = _setup(tmp_path, reader, mailer=mailer)
    search = _add_search(db)

    requests = _tick(watcher)

    assert requests == 1
    assert db.get_search(search.id).next_check_at == NOW + timedelta(minutes=60)


def test_preview_una_pagina_sin_paced(tmp_path: Path) -> None:
    reader = SearchReader([_page([_listing(1)])])
    db, watcher, factory, guard = _setup(tmp_path, reader)

    page = asyncio.run(watcher.preview("todocoleccion", SearchQuery(text="tintin")))

    assert page.listings[0].listing_id == "1"
    assert reader.calls == [("todocoleccion", "tintin", None, DIRECT, False)]


def test_preview_avisa_si_la_tienda_esta_en_pausa(tmp_path: Path) -> None:
    reader = SearchReader([_page([])])
    db, watcher, factory, guard = _setup(tmp_path, reader)
    db.set_store_blocked("todocoleccion", 1, NOW + timedelta(hours=1), "captcha", NOW)

    with pytest.raises(RuntimeError, match="pausa"):
        asyncio.run(watcher.preview("todocoleccion", SearchQuery(text="x")))
    assert reader.calls == []


def test_preview_avisa_si_esta_en_pausa_cruzada_sin_pedir(tmp_path: Path) -> None:
    reader = SearchReader([_page([])])
    db, watcher, factory, guard = _setup(tmp_path, reader)
    guard.handle_blocked(
        "todocoleccion", "todocoleccion", Route(DIRECT, None), Blocked("captcha"), NOW
    )

    with pytest.raises(RuntimeError, match="pausa"):
        asyncio.run(watcher.preview("todocoleccion", SearchQuery(text="x")))
    assert reader.calls == []


def test_preview_blocked_pausa_la_tienda_y_explica(tmp_path: Path) -> None:
    reader = SearchReader([Blocked("captcha")])
    db, watcher, factory, guard = _setup(tmp_path, reader)

    with pytest.raises(RuntimeError, match="bloqueado"):
        asyncio.run(watcher.preview("todocoleccion", SearchQuery(text="x")))

    assert reader.calls == [("todocoleccion", "x", None, DIRECT, False)]
    assert db.get_store_state("todocoleccion").blocked_until is not None


def _add_relist(db: Database, search_id: int, listing_id: str):
    """Resultado pendiente de aviso que es un resubido de otro."""
    original = db.add_search_result(
        search_id,
        _listing(f"orig-{listing_id}"),
        first_seen_at=NOW,
        in_baseline=True,
        relist_of=None,
        reappeared=False,
        filtered=False,
    )
    return db.add_search_result(
        search_id,
        _listing(listing_id),
        first_seen_at=NOW,
        in_baseline=False,
        relist_of=original.id,
        reappeared=False,
        filtered=False,
    )


def _add_reappeared(db: Database, search_id: int, listing_id: str):
    """Resultado pendiente de aviso de un anuncio antiguo que reaparece."""
    return db.add_search_result(
        search_id,
        _listing(listing_id),
        first_seen_at=NOW,
        in_baseline=False,
        relist_of=None,
        reappeared=True,
        filtered=False,
    )


def test_apply_suppress_decide_por_busqueda(tmp_path: Path) -> None:
    db, watcher, factory, guard = _setup(tmp_path, SearchReader([]), mailer=FakeMailer())
    flagged = _add_search(db, text="con", suppress_relists=True)
    plain = _add_search(db, text="sin")
    _add_relist(db, flagged.id, "r1")
    notifiable = _add_relist(db, plain.id, "r2")

    kept = watcher._apply_suppress(db.pending_notifications(), NOW)

    assert [result.id for result in kept] == [notifiable.id]
    assert [result.id for result in db.pending_notifications()] == [notifiable.id]


def test_resumen_diario_omite_resubidos_solo_de_la_busqueda_marcada(tmp_path: Path) -> None:
    mailer = FakeMailer()
    clock = FakeClock(datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc))
    db, watcher, factory, guard = _setup(
        tmp_path, SearchReader([]), mailer=mailer, clock=clock
    )
    db.set_setting(SETTING_SEARCH_NOTIFY_MODE, "daily")
    flagged = _add_search(db, text="con", suppress_relists=True, next_check_at=NOW + timedelta(days=9))
    plain = _add_search(db, text="sin", next_check_at=NOW + timedelta(days=9))
    _add_relist(db, flagged.id, "r1")
    _add_relist(db, plain.id, "r2")

    _tick(watcher)

    assert len(mailer.sent) == 1
    assert "r2" in mailer.sent[0][2]
    assert "r1" not in mailer.sent[0][2]
    assert db.pending_notifications() == []


def test_resumen_diario_omite_reaparecidos_solo_de_la_busqueda_marcada(tmp_path: Path) -> None:
    mailer = FakeMailer()
    clock = FakeClock(datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc))
    db, watcher, factory, guard = _setup(
        tmp_path, SearchReader([]), mailer=mailer, clock=clock
    )
    db.set_setting(SETTING_SEARCH_NOTIFY_MODE, "daily")
    flagged = _add_search(db, text="con", suppress_relists=True, next_check_at=NOW + timedelta(days=9))
    plain = _add_search(db, text="sin", next_check_at=NOW + timedelta(days=9))
    _add_reappeared(db, flagged.id, "r1")
    _add_reappeared(db, plain.id, "r2")

    _tick(watcher)

    assert len(mailer.sent) == 1
    assert "r2" in mailer.sent[0][2]
    assert "r1" not in mailer.sent[0][2]
    assert db.pending_notifications() == []


def test_correo_inmediato_omite_resubidos_solo_de_la_busqueda_marcada(tmp_path: Path) -> None:
    mailer = FakeMailer()
    first = _page([_listing("a1", title="Reloj Omega", price_cents=10000)])
    relist = _page([_listing("b2", title="RELOJ ÓMEGA", price_cents=10000)])
    reader = SearchReader([first, first, relist, relist])
    clock = FakeClock(NOW)
    db, watcher, factory, guard = _setup(tmp_path, reader, mailer=mailer, clock=clock)
    db.set_setting(SETTING_SEARCH_NOTIFY_MODE, NOTIFY_PER_PASS)
    flagged = _add_search(db, text="zzmarcada", refresh_hours=1, suppress_relists=True)
    plain = _add_search(db, text="zzlibre", refresh_hours=1)

    _tick(watcher)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)

    assert len(mailer.sent) == 1
    mail_text = mailer.sent[0][0] + mailer.sent[0][1]
    assert "zzlibre" in mail_text
    assert "zzmarcada" not in mail_text
    assert [r for r in db.pending_notifications() if r.search_id == flagged.id] == []
    assert [r for r in db.pending_notifications() if r.search_id == plain.id] == []


# --- pasadas incompletas y punto de partida ---


def test_pasada_incompleta_suma_y_completa_reinicia(tmp_path: Path) -> None:
    reader = SearchReader(
        [
            _page([_listing(1)]),
            _page([_listing(2)], next_cursor="c1"),
            NetworkError("sin red"),
            _page([_listing(3)]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, _factory, _guard = _setup(tmp_path, reader, clock=clock)
    search = _add_search(db, refresh_hours=1)

    _tick(watcher)
    assert db.get_search(search.id).incomplete_passes == 0

    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)
    current = db.get_search(search.id)
    assert current.incomplete_passes == 1
    assert "2" in db.seen_listing_ids(search.id)

    clock.now += timedelta(hours=2)
    _tick(watcher)
    assert db.get_search(search.id).incomplete_passes == 0


def test_fallo_en_la_primera_pagina_no_cambia_el_contador(tmp_path: Path) -> None:
    reader = SearchReader(
        [
            _page([_listing(1)]),
            _page([_listing(2)], next_cursor="c1"),
            NetworkError("sin red"),
            NetworkError("sin red otra vez"),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, _factory, _guard = _setup(tmp_path, reader, clock=clock)
    search = _add_search(db, refresh_hours=1)

    _tick(watcher)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)
    assert db.get_search(search.id).incomplete_passes == 1

    clock.now += timedelta(hours=2)
    _tick(watcher)
    assert db.get_search(search.id).incomplete_passes == 1


def test_pasada_incompleta_no_para_en_un_id_visto(tmp_path: Path) -> None:
    reader = SearchReader(
        [
            _page([_listing(1)]),
            _page([_listing(2)], next_cursor="c1"),
            NetworkError("sin red"),
            _page([_listing(1)], next_cursor="c1"),
            _page([_listing(3)]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, _factory, _guard = _setup(tmp_path, reader, clock=clock)
    search = _add_search(db, refresh_hours=1)

    _tick(watcher)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)
    assert db.get_search(search.id).incomplete_passes == 1
    assert len(reader.calls) == 3

    clock.now += timedelta(hours=2)
    _tick(watcher)
    assert len(reader.calls) == 5
    assert "3" in db.seen_listing_ids(search.id)


def test_incompleta_no_fija_baseline_y_completa_usa_lo_visto(
    tmp_path: Path,
) -> None:
    reader = SearchReader(
        [
            _page([_listing("10", numeric_id=10)], next_cursor="c1"),
            NetworkError("sin red"),
            _page([_listing("10", numeric_id=10), _listing("9", numeric_id=9)]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, _factory, _guard = _setup(tmp_path, reader, clock=clock)
    search = _add_search(db, refresh_hours=1)

    _tick(watcher)
    current = db.get_search(search.id)
    assert current.baseline_at is None
    assert current.incomplete_passes == 1
    assert "10" in db.seen_listing_ids(search.id)

    second_now = NOW + timedelta(hours=2)
    clock.now = second_now
    _tick(watcher)
    current = db.get_search(search.id)
    assert current.baseline_at == second_now
    assert current.baseline_max_numeric_id == 10
    assert "9" in db.seen_listing_ids(search.id)


def test_tercera_incompleta_seguida_fija_baseline(tmp_path: Path) -> None:
    reader = SearchReader(
        [
            _page([_listing("10", numeric_id=10)], next_cursor="c1"),
            NetworkError("sin red"),
            _page([_listing("10", numeric_id=10)], next_cursor="c1"),
            NetworkError("sin red"),
            _page([_listing("10", numeric_id=10)], next_cursor="c1"),
            NetworkError("sin red"),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, _factory, _guard = _setup(tmp_path, reader, clock=clock)
    search = _add_search(db, refresh_hours=1)

    _tick(watcher)
    clock.now = NOW + timedelta(hours=2)
    _tick(watcher)
    assert db.get_search(search.id).baseline_at is None

    third_now = NOW + timedelta(hours=4)
    clock.now = third_now
    _tick(watcher)
    current = db.get_search(search.id)
    assert current.baseline_at == third_now
    assert current.baseline_max_numeric_id == 10
    assert current.incomplete_passes == 3
    assert current.had_results is True


# --- aislamiento del tick ---


def test_tick_aisla_una_busqueda_rota(tmp_path: Path, monkeypatch) -> None:
    reader = SearchReader([_page([_listing("a1")]), _page([_listing("b1")])])
    db, watcher, _factory, _guard = _setup(tmp_path, reader)
    rota = _add_search(db, text="rota", refresh_hours=1)
    buena = _add_search(db, text="buena", refresh_hours=1)
    original = watcher._store_results

    def store(search, pages, seen, now):
        if search.query_text == "rota":
            raise RuntimeError("boom")
        return original(search, pages, seen, now)

    monkeypatch.setattr(watcher, "_store_results", store)

    requests = _tick(watcher)

    assert requests == 1
    current = db.get_search(rota.id)
    assert current.last_error is not None
    assert "Error inesperado" in current.last_error
    assert current.next_check_at == watcher.next_check_for(current, NOW)
    assert db.seen_listing_ids(buena.id) == {"b1"}
    errors = [event for event in db.list_events() if event.level == "error"]
    assert len(errors) == 1
    assert "boom" in errors[0].message


def test_tick_salta_la_busqueda_borrada_al_fallar(tmp_path: Path, monkeypatch) -> None:
    reader = SearchReader([_page([_listing("a1")])])
    db, watcher, _factory, _guard = _setup(tmp_path, reader)
    search = _add_search(db, refresh_hours=1)

    def store(current_search, pages, seen, now):
        db.delete_search(current_search.id)
        raise RuntimeError("boom")

    monkeypatch.setattr(watcher, "_store_results", store)

    assert _tick(watcher) == 0
    assert db.get_search(search.id) is None
    assert [event for event in db.list_events() if event.level == "error"] == []


def test_fallo_al_avisar_no_tumba_la_pasada(tmp_path: Path, monkeypatch) -> None:
    reader = SearchReader([_page([_listing("a1")])])
    db, watcher, _channel, _guard = _setup(tmp_path, reader)
    search = _add_search(db, refresh_hours=1)

    def boom(now):
        raise RuntimeError("aviso roto")

    monkeypatch.setattr(watcher, "_send_pending_notifications", boom)

    requests = _tick(watcher)

    assert requests == 1
    assert db.seen_listing_ids(search.id) == {"a1"}


# --- avisos: sin vías, caídos y reintentos de la librería ---


def test_aviso_sin_vias_se_marca_y_no_avisa_de_correo(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc))
    db, watcher, _channel, _guard = _setup(
        tmp_path, SearchReader([]), mailer=None, clock=clock
    )
    search = _add_search(db, next_check_at=clock.now + timedelta(days=2))
    _add_relist(db, search.id, "r1")

    _tick(watcher)

    assert [r for r in db.pending_notifications() if r.search_id == search.id] == []
    assert not any(
        "no está configurado" in event.message for event in db.list_events()
    )


def test_aviso_con_smtp_caido_no_repite_y_la_libreria_reintenta(
    tmp_path: Path,
) -> None:
    clock = FakeClock(datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc))
    mailer = FakeMailer(error=MailError("smtp caído"))
    db, watcher, _channel, _guard = _setup(
        tmp_path, SearchReader([]), mailer=mailer, clock=clock
    )
    search = _add_search(db, next_check_at=clock.now + timedelta(days=2))
    _add_relist(db, search.id, "r1")

    _tick(watcher)
    assert mailer.attempts == 1
    assert [r for r in db.pending_notifications() if r.search_id == search.id] == []

    mailer.error = None
    clock.now += timedelta(minutes=2)
    _tick(watcher)
    assert mailer.attempts == 2
    assert len(mailer.sent) == 1

    clock.now += timedelta(minutes=5)
    _tick(watcher)
    assert len(mailer.sent) == 1


def test_aviso_de_vacio_sin_vias_no_repite_hasta_rearmar(tmp_path: Path) -> None:
    reader = SearchReader([_page(no_results=True)] * 3)
    clock = FakeClock(NOW)
    db, watcher, _channel, _guard = _setup(
        tmp_path, reader, mailer=None, clock=clock
    )
    search = _add_search(db, refresh_hours=1)
    db.record_search_pass(
        search.id,
        checked_at=NOW,
        next_check_at=NOW,
        had_results=True,
        empty_streak=2,
        empty_alert_sent=False,
        baseline_at=NOW,
        baseline_max_numeric_id=None,
    )

    _tick(watcher)
    warnings = [event for event in db.list_events() if event.level == "warning"]
    assert warnings
    assert db.get_search(search.id).empty_alert_sent is True

    clock.now += timedelta(hours=2)
    _tick(watcher)
    assert len(
        [event for event in db.list_events() if event.level == "warning"]
    ) == len(warnings)
    assert db.get_search(search.id).empty_alert_sent is True


def test_aviso_de_vacio_smtp_caido_la_libreria_reintenta(tmp_path: Path) -> None:
    reader = SearchReader([_page(no_results=True)] * 4)
    clock = FakeClock(NOW)
    mailer = FakeMailer(error=MailError("smtp caído"))
    db, watcher, _channel, _guard = _setup(
        tmp_path, reader, mailer=mailer, clock=clock
    )
    search = _add_search(db, refresh_hours=1)
    db.record_search_pass(
        search.id,
        checked_at=NOW,
        next_check_at=NOW,
        had_results=True,
        empty_streak=2,
        empty_alert_sent=False,
        baseline_at=NOW,
        baseline_max_numeric_id=None,
    )

    _tick(watcher)
    assert mailer.attempts == 1
    assert db.get_search(search.id).empty_alert_sent is True
    warnings = [event for event in db.list_events() if event.level == "warning"]
    assert len(warnings) == 1

    mailer.error = None
    clock.now += timedelta(minutes=2)
    _tick(watcher)
    assert mailer.attempts == 2
    assert len(mailer.sent) == 1


# --- días vacíos de Wallapop ---


def test_wallapop_dias_vacios_sigue_como_mucho_los_dias(tmp_path: Path) -> None:
    reader = SearchReader(
        [
            _page([_listing("w1")]),
            _page([], next_cursor="c1"),
            _page([], next_cursor="c2"),
            _page([]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, _factory, _guard = _setup(tmp_path, reader, clock=clock)
    _add_search(db, source_id="wallapop", refresh_hours=1)

    _tick(watcher)
    clock.now = NOW + timedelta(days=1, hours=1)
    _tick(watcher)

    assert len(reader.calls) == 3


def test_wallapop_dias_vacios_sin_last_checked_no_sigue(tmp_path: Path) -> None:
    reader = SearchReader(
        [_page([], next_cursor="c1"), _page([_listing("w1")])]
    )
    db, watcher, _factory, _guard = _setup(tmp_path, reader)
    _add_search(db, source_id="wallapop")

    requests = _tick(watcher)

    assert requests == 1
    assert len(reader.calls) == 1


def test_wallapop_dias_vacios_respeta_el_tope_de_paginas(tmp_path: Path) -> None:
    reader = SearchReader(
        [
            _page([_listing("w1")]),
            _page([], next_cursor="c1"),
            _page([], next_cursor="c2"),
            _page([], next_cursor="c3"),
            _page([], next_cursor="c4"),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, _factory, _guard = _setup(tmp_path, reader, clock=clock)
    _add_search(db, source_id="wallapop", refresh_hours=1)

    _tick(watcher)
    clock.now = NOW + timedelta(days=10)
    _tick(watcher)

    assert len(reader.calls) == 4  # la primera pasada más el tope de 3 páginas


# --- tope en UTC con cambio de hora ---


def test_next_check_no_supera_now_mas_intervalo_en_utc_con_cambio_de_hora(
    tmp_path: Path,
) -> None:
    db, watcher, _factory, _guard = _setup(
        tmp_path,
        SearchReader([]),
        config=Config(refresh_jitter_ratio=0.0, quiet_hours=""),
    )
    search = _add_search(db, refresh_hours=24)
    madrid = ZoneInfo("Europe/Madrid")
    for now in (
        datetime(2026, 10, 25, 0, 30, tzinfo=madrid),
        datetime(2026, 3, 29, 0, 30, tzinfo=madrid),
    ):
        limit = now.astimezone(timezone.utc) + timedelta(hours=24)
        target = watcher.next_check_for(search, now)
        assert target.astimezone(timezone.utc) <= limit
    fall_back = datetime(2026, 10, 25, 0, 30, tzinfo=madrid)
    assert watcher.next_check_for(search, fall_back).astimezone(timezone.utc) == (
        fall_back.astimezone(timezone.utc) + timedelta(hours=24)
    )


def test_aviso_por_pasada_sin_resultados_nuevos_no_repite(tmp_path: Path) -> None:
    reader = SearchReader(
        [_page([_listing(1)]), _page([_listing(2)]), _page([_listing(2)])]
    )
    clock = FakeClock(NOW)
    mailer = FakeMailer()
    db, watcher, _channel, _guard = _setup(
        tmp_path, reader, mailer=mailer, clock=clock
    )
    _add_search(db, refresh_hours=2)
    _tick(watcher)
    clock.now += timedelta(hours=3)
    _tick(watcher)
    assert len(mailer.sent) == 1

    clock.now += timedelta(hours=3)
    _tick(watcher)
    assert len(mailer.sent) == 1
    assert len(reader.calls) == 3


def test_wallapop_recupera_una_pasada_incompleta_a_traves_de_un_dia_vacio(
    tmp_path: Path,
) -> None:
    reader = SearchReader(
        [
            _page([_listing("w1")]),
            _page([_listing("w2")], next_cursor="c1"),
            NetworkError("sin red"),
            _page([], next_cursor="c1"),
            _page([_listing("w3")]),
        ]
    )
    clock = FakeClock(NOW)
    db, watcher, _factory, _guard = _setup(tmp_path, reader, clock=clock)
    search = _add_search(db, source_id="wallapop", refresh_hours=1)
    for _ in range(3):
        _tick(watcher)
        clock.now += timedelta(hours=2)
    assert "w3" in db.seen_listing_ids(search.id)


@pytest.mark.parametrize("campo", ["category", "max_price_cents"])
def test_editar_lo_que_se_pide_durante_la_pasada_descarta_lo_leido(
    tmp_path: Path, campo: str
) -> None:
    clock = FakeClock(NOW)

    class EditingReader(SearchReader):
        def search(self, *args, **kwargs):
            page = super().search(*args, **kwargs)
            valores = {
                "query_text": search.query_text,
                "min_price_cents": None,
                "max_price_cents": 1000,
                "excluded_words": search.excluded_words,
                "category": None,
                "refresh_hours": 1,
                "now": NOW,
            }
            valores[campo] = {"category": "otra", "max_price_cents": 5000}[campo]
            db.update_search(search.id, **valores)
            return page

    db, watcher, _factory, _guard = _setup(
        tmp_path, EditingReader([_page([_listing(1)])]), clock=clock
    )
    search = db.add_search(
        "todocoleccion",
        "tintin",
        min_price_cents=None,
        max_price_cents=1000,
        category=None,
        excluded_words="",
        refresh_hours=1,
        next_check_at=NOW,
        now=NOW,
    )
    _tick(watcher)
    assert not [event for event in db.list_events() if event.level == "error"]
    assert db.get_search(search.id).baseline_at is None
    assert db.seen_listing_ids(search.id) == set()


def test_aviso_de_resultados_campos_y_corte_tras_notify(
    tmp_path: Path, monkeypatch
) -> None:
    reader = SearchReader(
        [_page([_listing("a1")]), _page([_listing("2", title="Nuevo", price_cents=1234)])]
    )
    clock = FakeClock(NOW)
    mailer = FakeMailer()
    db, watcher, _channel, _guard = _setup(
        tmp_path, reader, mailer=mailer, clock=clock
    )
    search = _add_search(db, refresh_hours=1)
    _tick(watcher)

    original = db.mark_notified
    calls = {"n": 0}

    def flaky(ids, at):
        calls["n"] += 1
        if calls["n"] <= 2:  # tras la búsqueda y al acabar la pasada
            raise RuntimeError("corte")
        original(ids, at)

    monkeypatch.setattr(db, "mark_notified", flaky)
    clock.now += timedelta(hours=2)
    asyncio.run(watcher.tick())

    pending = [r for r in db.pending_notifications() if r.search_id == search.id]
    assert len(pending) == 1
    result = pending[0]
    deliveries = watcher._notifier._store.list_pending_deliveries("email")
    assert len(deliveries) == 1
    notice = deliveries[0].notice
    assert (notice.level, notice.kind) == ("info", "results")
    assert notice.title == "1 anuncio nuevo de «tintin» en todocoleccion"
    assert notice.url == result.url
    assert notice.data == {"search_id": search.id, "results": [[result.id, result.listing_id]]}
    key = compose_results_notification(search, "todocoleccion", [result])[3]
    assert watcher._notifier._store.find_notice_by_dedupe(key) is not None

    _tick(watcher)
    assert [r for r in db.pending_notifications() if r.search_id == search.id] == []
    assert len(mailer.sent) == 1


def test_aviso_de_vacio_campos_y_corte_tras_notify(tmp_path: Path, monkeypatch) -> None:
    reader = SearchReader([_page(no_results=True), _page(no_results=True)])
    clock = FakeClock(NOW)
    mailer = FakeMailer()
    db, watcher, _channel, _guard = _setup(
        tmp_path, reader, mailer=mailer, clock=clock
    )
    search = _add_search(db, refresh_hours=1)
    db.record_search_pass(
        search.id,
        checked_at=NOW,
        next_check_at=NOW,
        had_results=True,
        empty_streak=2,
        empty_alert_sent=False,
        baseline_at=NOW,
        baseline_max_numeric_id=None,
    )
    original = db.record_search_pass
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("corte")
        original(*args, **kwargs)

    monkeypatch.setattr(db, "record_search_pass", flaky)
    asyncio.run(watcher.tick())

    deliveries = watcher._notifier._store.list_pending_deliveries("email")
    assert len(deliveries) == 1
    notice = deliveries[0].notice
    assert (notice.level, notice.kind, notice.url) == ("normal", "empty", None)
    assert "«tintin»" in notice.title

    clock.now += timedelta(hours=2)
    _tick(watcher)
    assert db.get_search(search.id).empty_alert_sent is True
    assert len(mailer.sent) == 1


def test_paso_de_correo_fallido_retiene_los_anuncios_hasta_tener_via(tmp_path: Path) -> None:
    reader = SearchReader(
        [_page([_listing("a1")]), _page([_listing("2", title="Nuevo", price_cents=1234)])]
    )
    clock = FakeClock(NOW)
    db, watcher, _channel, _guard = _setup(tmp_path, reader, clock=clock)
    db.set_setting("smtp_user", "yo@ejemplo.es")
    db.set_setting("smtp_app_password", "clave")
    _add_search(db, refresh_hours=1)
    _tick(watcher)
    clock.now += timedelta(hours=2)
    _tick(watcher)
    assert len(db.pending_notifications()) == 1

    status, payload = handle(watcher._notifier, "POST", "/channels/app", {"on": True})
    assert status == 200, payload
    _tick(watcher)
    assert db.pending_notifications() == []


def test_cada_busqueda_avisa_al_acabar_sin_esperar_a_las_demas(tmp_path: Path) -> None:
    clock = FakeClock(NOW)
    created_before_second: list[int] = []

    class Reader(SearchReader):
        def search(self, *args, **kwargs):
            if len(created_before_second) < 1 and seen["n"] == 3:
                created_before_second.append(
                    len(watcher._notifier._store.list_pending_deliveries("email"))
                )
            seen["n"] += 1
            return super().search(*args, **kwargs)

    seen = {"n": 0}
    reader = Reader(
        [
            _page([_listing("a1")]),
            _page([_listing("b1")]),
            _page([_listing("2", title="Nuevo", price_cents=1234)]),
            _page([_listing("3", title="Otro", price_cents=1234)]),
        ]
    )
    db, watcher, _channel, _guard = _setup(
        tmp_path, reader, mailer=FakeMailer(), clock=clock
    )
    _add_search(db, text="uno", refresh_hours=1)
    _add_search(db, text="dos", refresh_hours=1)
    _tick(watcher)
    clock.now += timedelta(hours=2)
    _tick(watcher)
    assert created_before_second == [1]
