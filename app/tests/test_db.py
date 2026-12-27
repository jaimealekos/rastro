"""Pruebas del módulo `db`."""

import sqlite3
import stat
import threading
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from rastro.db import (
    BlockedSeller,
    Database,
    DuplicateItem,
    DuplicateUser,
    Item,
    ItemStats,
    RequestLog,
    Search,
    SearchResult,
    StoreState,
)
from rastro.searches.base import Listing, normalize_title


NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
_NAIVE = datetime(2026, 1, 1, 12, 0)


def _database(tmp_path: Path) -> Database:
    database = Database(tmp_path / "data" / "test.db")
    database.init()
    return database


def _add_item(database: Database, url: str = "https://tienda/1", **kwargs: object) -> Item:
    values = {
        "store_id": "amazon",
        "url": url,
        "title": "Artículo",
        "image_url": None,
        "next_check_at": NOW,
        "now": NOW,
    }
    values.update(kwargs)
    return database.add_item(**values)  # type: ignore[arg-type]


# 1. init


def test_init_is_idempotent_and_creates_parent(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "test.db"
    database = Database(path)
    database.init()
    database.init()
    assert path.exists()
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


# 2. usuarios


def test_user_lifecycle(tmp_path: Path) -> None:
    database = _database(tmp_path)
    assert database.count_users() == 0

    user = database.create_user("ana", "hash1", NOW)
    assert (user.username, user.password_hash, user.created_at) == ("ana", "hash1", NOW)
    assert database.count_users() == 1
    assert database.get_user(user.id) == user
    assert database.get_user_by_name("ana") == user
    assert database.get_user(999) is None
    assert database.get_user_by_name("nadie") is None

    assert user.session_epoch == 0
    database.set_password_hash(user.id, "hash2")
    changed = database.get_user(user.id)
    assert changed.password_hash == "hash2"
    assert changed.session_epoch == 1


def test_migra_una_base_sin_session_epoch(tmp_path: Path) -> None:
    path = tmp_path / "data" / "v5.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, "
            "password_hash TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
            ("ana", "h", NOW.isoformat()),
        )
        conn.execute("PRAGMA user_version = 5")

    database = Database(path)
    database.init()

    user = database.get_user_by_name("ana")
    assert (user.password_hash, user.session_epoch) == ("h", 0)


def test_duplicate_user_is_rejected(tmp_path: Path) -> None:
    database = _database(tmp_path)
    database.create_user("ana", "hash1", NOW)
    with pytest.raises(DuplicateUser):
        database.create_user("ana", "hash2", NOW)


# 3. artículos


def test_add_and_get_item(tmp_path: Path) -> None:
    database = _database(tmp_path)
    item = database.add_item("amazon", "https://tienda/1", "Título", "https://img/1", NOW, NOW)
    assert item.refresh_hours is None
    assert item.alert_below_cents is None
    assert item.alert_above_cents is None
    assert item.alert_below_fired is False
    assert item.alert_above_fired is False
    assert item.last_price_cents is None
    assert item.last_available is None
    assert item.last_checked_at is None
    assert item.last_error is None
    assert item.next_check_at == NOW
    assert item.created_at == NOW

    assert database.get_item(item.id) == item
    assert database.get_item(999) is None
    assert database.get_item_by_url("https://tienda/1") == item
    assert database.get_item_by_url("https://otra/2") is None


def test_duplicate_item_is_rejected(tmp_path: Path) -> None:
    database = _database(tmp_path)
    _add_item(database)
    with pytest.raises(DuplicateItem):
        _add_item(database)


# 4. orden de list_items


def test_list_items_ordena_por_position_y_agrupa_por_tienda(tmp_path: Path) -> None:
    database = _database(tmp_path)
    _add_item(database, url="https://a/1", store_id="pcc", title="beta")
    _add_item(database, url="https://a/2", store_id="amazon", title="Zeta")
    _add_item(database, url="https://a/3", store_id="amazon", title="alfa")
    assert [(item.store_id, item.title) for item in database.list_items()] == [
        ("amazon", "alfa"),
        ("amazon", "Zeta"),
        ("pcc", "beta"),
    ]


def test_reorder_items_cambia_el_orden_y_rechaza_ids_ajenos(tmp_path: Path) -> None:
    database = _database(tmp_path)
    first = _add_item(database, url="https://a/1", title="A")
    second = _add_item(database, url="https://a/2", title="B")
    third = _add_item(database, url="https://a/3", title="C")
    other = _add_item(database, url="https://p/1", store_id="pcc", title="Otra")

    database.reorder_items("amazon", [third.id, first.id, second.id])

    expected = [third.id, first.id, second.id]
    assert [
        item.id for item in database.list_items() if item.store_id == "amazon"
    ] == expected
    for bad in (
        [first.id, second.id],
        [first.id, second.id, third.id, other.id],
        [first.id, first.id, second.id],
    ):
        with pytest.raises(ValueError):
            database.reorder_items("amazon", bad)
    assert [
        item.id for item in database.list_items() if item.store_id == "amazon"
    ] == expected


# 5. due_items


def test_due_items_includes_past_and_now(tmp_path: Path) -> None:
    database = _database(tmp_path)
    past = _add_item(database, url="https://a/1", next_check_at=NOW - timedelta(hours=1))
    _add_item(database, url="https://a/2", next_check_at=NOW + timedelta(hours=1))
    exact = _add_item(database, url="https://a/3", next_check_at=NOW)
    assert [item.id for item in database.due_items(NOW)] == [past.id, exact.id]


# 6. record_reading y record_item_error


def test_record_reading_updates_item(tmp_path: Path) -> None:
    database = _database(tmp_path)
    item = _add_item(database, title="Original", image_url="https://img/1")
    later = NOW + timedelta(hours=2)

    reading = database.record_reading(item.id, later, 1000, True, None, None, later)
    assert reading.item_id == item.id
    assert reading.taken_at == later
    assert reading.price_cents == 1000
    assert reading.available is True

    updated = database.get_item(item.id)
    assert updated.title == "Original"
    assert updated.image_url == "https://img/1"
    assert updated.last_price_cents == 1000
    assert updated.last_available is True
    assert updated.last_checked_at == later
    assert updated.next_check_at == later

    database.record_reading(
        item.id, later + timedelta(hours=2), 2000, False, "Nuevo", "https://img/2", later
    )
    updated = database.get_item(item.id)
    assert updated.title == "Nuevo"
    assert updated.image_url == "https://img/2"
    assert updated.last_price_cents == 2000
    assert updated.last_available is False


def test_record_reading_clears_last_error(tmp_path: Path) -> None:
    database = _database(tmp_path)
    item = _add_item(database)
    database.record_item_error(item.id, "fallo de red", NOW + timedelta(hours=1))
    assert database.get_item(item.id).last_error == "fallo de red"

    database.record_reading(item.id, NOW, 100, True, None, None, NOW)
    assert database.get_item(item.id).last_error is None


def test_record_item_error_keeps_last_checked_at(tmp_path: Path) -> None:
    database = _database(tmp_path)
    item = _add_item(database)
    checked = NOW + timedelta(hours=1)
    database.record_reading(item.id, checked, 100, True, None, None, checked)

    next_check = checked + timedelta(hours=3)
    database.record_item_error(item.id, "caída", next_check)
    updated = database.get_item(item.id)
    assert updated.last_error == "caída"
    assert updated.last_checked_at == checked
    assert updated.next_check_at == next_check


@pytest.mark.parametrize(
    "operation",
    [
        pytest.param(lambda db: db.postpone_item(999, NOW), id="postpone_item"),
        pytest.param(
            lambda db: db.record_reading(999, NOW, 100, True, None, None, NOW),
            id="record_reading",
        ),
        pytest.param(lambda db: db.record_item_error(999, "x", NOW), id="record_item_error"),
        pytest.param(lambda db: db.set_alert_fired(999, below=True), id="set_alert_fired"),
    ],
)
def test_item_operations_on_missing_item_raise(
    tmp_path: Path, operation: Callable[[Database], object]
) -> None:
    database = _database(tmp_path)
    with pytest.raises(KeyError):
        operation(database)


# 7. readings


def test_readings_limit_returns_last_in_ascending_order(tmp_path: Path) -> None:
    database = _database(tmp_path)
    item = _add_item(database)
    for index in range(5):
        database.record_reading(
            item.id, NOW + timedelta(hours=index), 1000 + index, True, None, None, NOW
        )
    assert [reading.price_cents for reading in database.readings(item.id)] == [
        1000,
        1001,
        1002,
        1003,
        1004,
    ]
    assert [reading.price_cents for reading in database.readings(item.id, limit=2)] == [1003, 1004]


# 8. item_stats


def test_item_stats(tmp_path: Path) -> None:
    database = _database(tmp_path)
    item = _add_item(database)
    for index, price in enumerate([1000, None, 3000, 2000]):
        database.record_reading(
            item.id, NOW + timedelta(hours=index), price, True, None, None, NOW
        )
    assert database.item_stats(item.id) == ItemStats(
        count=3, min_cents=1000, max_cents=3000, avg_cents=2000, first_at=NOW
    )


def test_item_stats_without_readings(tmp_path: Path) -> None:
    database = _database(tmp_path)
    item = _add_item(database)
    assert database.item_stats(item.id) == ItemStats(0, None, None, None, None)


# 9. delete_item


def test_delete_item_cascades_readings_and_keeps_events(tmp_path: Path) -> None:
    path = tmp_path / "data" / "test.db"
    database = Database(path)
    database.init()
    item = _add_item(database)
    database.record_reading(item.id, NOW, 100, True, None, None, NOW)
    database.add_event("info", "creado", NOW, item_id=item.id)

    database.delete_item(item.id)
    assert database.get_item(item.id) is None

    with sqlite3.connect(path) as conn:
        readings = conn.execute(
            "SELECT COUNT(*) FROM readings WHERE item_id = ?", (item.id,)
        ).fetchone()[0]
        events = conn.execute(
            "SELECT COUNT(*) FROM events WHERE item_id = ?", (item.id,)
        ).fetchone()[0]
    assert readings == 0
    assert events == 1

    database.delete_item(999)  # no falla


# 10. update_item_settings


def test_update_item_settings_resets_fired_flags(tmp_path: Path) -> None:
    database = _database(tmp_path)
    item = _add_item(database)
    database.set_alert_fired(item.id, below=True, above=True)
    assert database.get_item(item.id).alert_below_fired is True
    assert database.get_item(item.id).alert_above_fired is True

    updated = database.update_item_settings(item.id, 6, 1000, 2000, False, None)
    assert (updated.refresh_hours, updated.alert_below_cents, updated.alert_above_cents) == (
        6,
        1000,
        2000,
    )
    assert updated.alert_below_fired is False
    assert updated.alert_above_fired is False

    cleared = database.update_item_settings(item.id, None, None, None, False, None)
    assert cleared.refresh_hours is None
    assert cleared.alert_below_cents is None
    assert cleared.alert_above_cents is None


def test_update_item_settings_guarda_alert_any_change(tmp_path: Path) -> None:
    database = _database(tmp_path)
    item = _add_item(database)
    assert item.alert_any_change is False

    activado = database.update_item_settings(item.id, None, None, None, True, None)
    assert activado.alert_any_change is True
    assert database.get_item(item.id).alert_any_change is True

    desactivado = database.update_item_settings(item.id, None, None, None, False, None)
    assert desactivado.alert_any_change is False


def test_update_item_settings_missing_item_raises(tmp_path: Path) -> None:
    database = _database(tmp_path)
    with pytest.raises(KeyError):
        database.update_item_settings(999, None, None, None, False, None)


def test_set_alert_fired_only_changes_given_flags(tmp_path: Path) -> None:
    database = _database(tmp_path)
    item = _add_item(database)
    database.set_alert_fired(item.id, below=True)
    assert database.get_item(item.id).alert_below_fired is True
    assert database.get_item(item.id).alert_above_fired is False
    database.set_alert_fired(item.id, below=False)
    assert database.get_item(item.id).alert_below_fired is False


# 11. estado por tienda


def test_store_state_defaults_and_transitions(tmp_path: Path) -> None:
    database = _database(tmp_path)
    assert database.get_store_state("amazon") == StoreState(
        "amazon", 0, None, None, None, None
    )

    blocked_until = NOW + timedelta(hours=1)
    database.set_store_blocked("amazon", 2, blocked_until, "bloqueada", NOW)
    state = database.get_store_state("amazon")
    assert (state.backoff_step, state.blocked_until, state.last_error) == (
        2,
        blocked_until,
        "bloqueada",
    )
    assert state.last_block_at == NOW

    database.set_store_error("amazon", "otro error")
    state = database.get_store_state("amazon")
    assert (state.backoff_step, state.blocked_until, state.last_error) == (
        2,
        blocked_until,
        "otro error",
    )

    database.set_store_ok("amazon", NOW + timedelta(minutes=5))
    state = database.get_store_state("amazon")
    assert (state.backoff_step, state.blocked_until, state.last_error) == (
        2,
        None,
        None,
    )
    assert state.last_ok_at == NOW + timedelta(minutes=5)
    assert state.last_block_at == NOW


def test_set_store_ok_conserva_escalon_y_fecha_de_bloqueo(tmp_path: Path) -> None:
    database = _database(tmp_path)
    database.set_store_blocked("amazon", 3, NOW + timedelta(hours=1), "captcha", NOW)

    database.set_store_ok("amazon", NOW + timedelta(minutes=1))

    state = database.get_store_state("amazon")
    assert state.backoff_step == 3
    assert state.last_block_at == NOW
    assert state.blocked_until is None


def test_migra_una_base_v1_conservando_su_fila(tmp_path: Path) -> None:
    path = tmp_path / "data" / "v1.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE store_state (
                store_id TEXT PRIMARY KEY,
                backoff_step INTEGER NOT NULL DEFAULT 0,
                blocked_until TEXT,
                last_ok_at TEXT,
                last_error TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO store_state (store_id, backoff_step, blocked_until, last_error) "
            "VALUES ('amazon', 4, NULL, 'previo')"
        )
        conn.execute("PRAGMA user_version = 1")

    database = Database(path)
    database.init()

    state = database.get_store_state("amazon")
    assert state.backoff_step == 4
    assert state.last_error == "previo"
    assert state.last_block_at is None
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(store_state)")}
        assert "last_block_at" in columns
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7


# 12. eventos


def test_list_events_orders_and_filters(tmp_path: Path) -> None:
    database = _database(tmp_path)
    database.add_event("info", "uno", NOW, store_id="amazon")
    database.add_event("error", "dos", NOW + timedelta(minutes=1), item_id=7)
    events = database.list_events()
    assert [event.message for event in events] == ["dos", "uno"]
    assert events[0].level == "error"
    assert events[0].item_id == 7
    assert [event.message for event in database.list_events(level="info")] == ["uno"]


def test_count_events_by_level(tmp_path: Path) -> None:
    database = _database(tmp_path)
    assert database.count_events() == {"info": 0, "warning": 0, "error": 0}
    database.add_event("info", "uno", NOW)
    database.add_event("info", "dos", NOW)
    database.add_event("error", "tres", NOW)
    assert database.count_events() == {"info": 2, "warning": 0, "error": 1}


def test_invalid_event_level_is_rejected(tmp_path: Path) -> None:
    database = _database(tmp_path)
    with pytest.raises(ValueError, match="Nivel de evento no válido"):
        database.add_event("debug", "no vale", NOW)


# 13. ajustes


def test_settings_get_set_and_delete(tmp_path: Path) -> None:
    database = _database(tmp_path)
    assert database.get_setting("clave") is None
    assert database.get_setting("clave", "defecto") == "defecto"
    database.set_setting("clave", "uno")
    assert database.get_setting("clave") == "uno"
    database.set_setting("clave", "dos")
    assert database.get_setting("clave") == "dos"
    database.set_setting("clave", None)
    assert database.get_setting("clave") is None


# 14. fechas


def test_aware_datetime_is_returned_in_utc(tmp_path: Path) -> None:
    database = _database(tmp_path)
    madrid = timezone(timedelta(hours=2))
    local = datetime(2026, 1, 1, 14, 0, tzinfo=madrid)

    user = database.create_user("ana", "hash", local)
    assert user.created_at.utcoffset() == timedelta(0)
    assert user.created_at == local

    item = database.add_item("amazon", "https://tienda/1", "T", None, local, local)
    assert item.next_check_at.utcoffset() == timedelta(0)

    reading = database.record_reading(item.id, local, 100, True, None, None, local)
    assert reading.taken_at.utcoffset() == timedelta(0)

    event = database.add_event("info", "hola", local)
    assert event.at.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    "operation",
    [
        pytest.param(
            lambda db: db.add_item("amazon", "https://tienda/1", "T", None, _NAIVE, NOW),
            id="add_item",
        ),
        pytest.param(
            lambda db: db.postpone_item(_add_item(db).id, _NAIVE),
            id="postpone_item",
        ),
        pytest.param(
            lambda db: db.record_reading(
                _add_item(db).id, _NAIVE, 100, True, None, None, NOW
            ),
            id="record_reading",
        ),
    ],
)
def test_naive_datetime_is_rejected(
    tmp_path: Path, operation: Callable[[Database], object]
) -> None:
    database = _database(tmp_path)
    with pytest.raises(ValueError, match="zona horaria"):
        operation(database)


# 15. registro de peticiones


def _log(at: datetime, **kwargs: object) -> RequestLog:
    values: dict[str, object] = {
        "at": at,
        "store_id": "amazon",
        "route": "directa",
        "url": "https://tienda/1",
        "outcome": "ok",
        "status": 200,
        "elapsed_ms": 123,
        "session_age_seconds": 5,
        "cookie_count": 2,
    }
    values.update(kwargs)
    return RequestLog(**values)  # type: ignore[arg-type]


def test_record_request_and_list_since_orders_and_filters(tmp_path: Path) -> None:
    database = _database(tmp_path)
    database.record_request(_log(NOW, url="https://tienda/1"))
    database.record_request(_log(NOW + timedelta(minutes=5), url="https://tienda/2"))
    database.record_request(
        _log(NOW + timedelta(minutes=10), outcome="blocked", status=429)
    )

    todas = database.list_requests(NOW)
    assert [log.url for log in todas] == [
        "https://tienda/1",
        "https://tienda/2",
        "https://tienda/1",
    ]
    assert todas[2].outcome == "blocked"
    assert todas[2].status == 429
    assert todas[2].elapsed_ms == 123
    assert todas[2].session_age_seconds == 5
    assert todas[2].cookie_count == 2

    desde = database.list_requests(NOW + timedelta(minutes=5))
    assert [log.url for log in desde] == ["https://tienda/2", "https://tienda/1"]


def test_record_request_status_puede_ser_none(tmp_path: Path) -> None:
    database = _database(tmp_path)
    database.record_request(_log(NOW, outcome="network", status=None))
    assert database.list_requests(NOW)[0].status is None


def test_una_base_sin_tabla_requests_la_gana_al_init(tmp_path: Path) -> None:
    path = tmp_path / "data" / "v2.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA user_version = 2")

    database = Database(path)
    database.init()
    database.record_request(_log(NOW))

    assert len(database.list_requests(NOW)) == 1


# 16. aplazar artículo


def test_postpone_item_solo_cambia_next_check_at(tmp_path: Path) -> None:
    database = _database(tmp_path)
    item = _add_item(database)
    database.record_item_error(item.id, "caída", NOW + timedelta(hours=1))

    cuando = NOW + timedelta(minutes=30)
    database.postpone_item(item.id, cuando)

    updated = database.get_item(item.id)
    assert updated.next_check_at == cuando
    assert updated.last_error == "caída"


def test_postpone_item_desconocido_lanza(tmp_path: Path) -> None:
    database = _database(tmp_path)
    with pytest.raises(KeyError):
        database.postpone_item(999, NOW)


# 17. concurrencia


def test_concurrent_event_inserts(tmp_path: Path) -> None:
    database = _database(tmp_path)

    def worker(name: str) -> None:
        for index in range(50):
            database.add_event("info", f"{name}-{index}", NOW)

    threads = [threading.Thread(target=worker, args=(name,)) for name in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(database.list_events(limit=1000)) == 100


# 18. búsquedas


def _add_search(
    database: Database,
    *,
    source_id: str = "todocoleccion",
    query_text: str = "tintin",
    **kwargs: object,
) -> Search:
    values: dict[str, object] = {
        "min_price_cents": None,
        "max_price_cents": None,
        "category": None,
        "excluded_words": "",
        "refresh_hours": None,
        "next_check_at": NOW,
        "now": NOW,
    }
    values.update(kwargs)
    return database.add_search(source_id, query_text, **values)  # type: ignore[arg-type]


def _listing(listing_id: str = "706066545", **kwargs: object) -> Listing:
    values: dict[str, object] = {
        "listing_id": listing_id,
        "title": "Tintín",
        "url": f"https://todocoleccion.net/{listing_id}",
        "price_cents": 1000,
        "image_url": None,
        "seller": None,
        "is_auction": False,
        "auction_ends_at": None,
        "listed_at": None,
        "numeric_id": int(listing_id) if listing_id.isdigit() else None,
    }
    values.update(kwargs)
    return Listing(**values)  # type: ignore[arg-type]


def _add_result(
    database: Database, search: Search, listing: Listing, **kwargs: object
) -> SearchResult:
    values: dict[str, object] = {
        "first_seen_at": NOW,
        "in_baseline": False,
        "relist_of": None,
        "reappeared": False,
        "filtered": False,
    }
    values.update(kwargs)
    return database.add_search_result(search.id, listing, **values)  # type: ignore[arg-type]


def test_migra_una_base_vieja_con_busquedas(tmp_path: Path) -> None:
    path = tmp_path / "data" / "vieja.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE items (
                id INTEGER PRIMARY KEY,
                store_id TEXT NOT NULL,
                url TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                image_url TEXT,
                refresh_hours INTEGER,
                alert_below_cents INTEGER,
                alert_above_cents INTEGER,
                alert_below_fired INTEGER NOT NULL DEFAULT 0,
                alert_above_fired INTEGER NOT NULL DEFAULT 0,
                last_price_cents INTEGER,
                last_available INTEGER,
                last_checked_at TEXT,
                last_error TEXT,
                next_check_at TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO items (store_id, url, title, next_check_at, created_at) "
            "VALUES ('amazon', 'https://tienda/1', 'Viejo', ?, ?)",
            (NOW.isoformat(), NOW.isoformat()),
        )
        conn.execute("PRAGMA user_version = 3")

    database = Database(path)
    database.init()

    item = database.get_item(1)
    assert item is not None
    assert item.title == "Viejo"
    assert item.auction_ends_at is None
    assert item.auction_alert_sent is False
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(items)")}
        assert {"auction_ends_at", "auction_alert_sent"} <= columns
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {"searches", "search_results", "blocked_sellers"} <= tables
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7


def test_migra_una_base_sin_alert_any_change(tmp_path: Path) -> None:
    path = tmp_path / "data" / "sin_columna.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE items (
                id INTEGER PRIMARY KEY,
                store_id TEXT NOT NULL,
                url TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                image_url TEXT,
                refresh_hours INTEGER,
                alert_below_cents INTEGER,
                alert_above_cents INTEGER,
                alert_below_fired INTEGER NOT NULL DEFAULT 0,
                alert_above_fired INTEGER NOT NULL DEFAULT 0,
                last_price_cents INTEGER,
                last_available INTEGER,
                last_checked_at TEXT,
                last_error TEXT,
                next_check_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                auction_ends_at TEXT,
                auction_alert_sent INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        conn.execute(
            "INSERT INTO items (store_id, url, title, next_check_at, created_at) "
            "VALUES ('amazon', 'https://tienda/1', 'Viejo', ?, ?)",
            (NOW.isoformat(), NOW.isoformat()),
        )

    database = Database(path)
    database.init()

    item = database.get_item(1)
    assert item is not None
    assert item.alert_any_change is False
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(items)")}
        assert "alert_any_change" in columns


def test_add_search_duplicados_y_texto_distinto(tmp_path: Path) -> None:
    database = _database(tmp_path)
    quoted = _add_search(database, query_text='"tintin"')
    plain = _add_search(database, query_text="tintin")
    assert quoted.id != plain.id
    assert quoted.active is True
    assert quoted.had_results is False
    assert quoted.empty_streak == 0
    assert quoted.created_at == NOW

    with pytest.raises(ValueError):
        _add_search(database, query_text='"tintin"')

    filtered = _add_search(database, query_text='"tintin"', min_price_cents=100)
    assert filtered.id != quoted.id


def test_list_searches_mas_reciente_primero(tmp_path: Path) -> None:
    database = _database(tmp_path)
    first = _add_search(database, query_text="a", now=NOW)
    second = _add_search(database, query_text="b", now=NOW + timedelta(minutes=1))
    assert [search.id for search in database.list_searches()] == [second.id, first.id]


def test_add_search_entra_arriba_de_su_tienda(tmp_path: Path) -> None:
    database = _database(tmp_path)
    first = _add_search(database, source_id="wallapop", query_text="uno")
    second = _add_search(database, source_id="wallapop", query_text="dos")
    other = _add_search(database, source_id="todocoleccion", query_text="tres")

    searches = database.list_searches()

    assert [s.id for s in searches if s.source_id == "wallapop"] == [second.id, first.id]
    assert [s.id for s in searches if s.source_id == "todocoleccion"] == [other.id]


def test_reorder_searches_cambia_el_orden_y_rechaza_ids_ajenos(tmp_path: Path) -> None:
    database = _database(tmp_path)
    first = _add_search(database, source_id="wallapop", query_text="a")
    second = _add_search(database, source_id="wallapop", query_text="b")
    third = _add_search(database, source_id="wallapop", query_text="c")
    other = _add_search(database, source_id="todocoleccion", query_text="d")

    database.reorder_searches("wallapop", [second.id, third.id, first.id])

    expected = [second.id, third.id, first.id]
    assert [
        s.id for s in database.list_searches() if s.source_id == "wallapop"
    ] == expected
    for bad in (
        [first.id, second.id],
        [first.id, second.id, third.id, other.id],
        [first.id, first.id, second.id],
    ):
        with pytest.raises(ValueError):
            database.reorder_searches("wallapop", bad)
    assert [
        s.id for s in database.list_searches() if s.source_id == "wallapop"
    ] == expected


def test_due_searches_respeta_active_y_fecha(tmp_path: Path) -> None:
    database = _database(tmp_path)
    past = _add_search(database, query_text="a", next_check_at=NOW - timedelta(hours=1))
    exact = _add_search(database, query_text="b", next_check_at=NOW)
    _add_search(database, query_text="c", next_check_at=NOW + timedelta(hours=1))
    paused = _add_search(database, query_text="d", next_check_at=NOW - timedelta(hours=2))
    database.set_search_active(paused.id, False)

    assert [search.id for search in database.due_searches(NOW)] == [past.id, exact.id]
    assert database.get_search(paused.id).active is False
    assert database.get_search(999) is None


def test_record_search_pass_had_results_y_baseline(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)

    database.record_search_pass(
        search.id,
        checked_at=NOW,
        next_check_at=NOW + timedelta(hours=24),
        had_results=False,
        empty_streak=0,
        empty_alert_sent=False,
        baseline_at=NOW,
        baseline_max_numeric_id=100,
    )
    updated = database.get_search(search.id)
    assert updated.had_results is False
    assert updated.baseline_at == NOW
    assert updated.baseline_max_numeric_id == 100
    assert updated.last_checked_at == NOW

    database.record_search_pass(
        search.id,
        checked_at=NOW + timedelta(hours=1),
        next_check_at=NOW + timedelta(hours=25),
        had_results=None,
        empty_streak=0,
        empty_alert_sent=False,
        baseline_at=None,
        baseline_max_numeric_id=None,
    )
    updated = database.get_search(search.id)
    assert updated.had_results is False
    assert updated.baseline_at == NOW
    assert updated.baseline_max_numeric_id == 100

    database.record_search_pass(
        search.id,
        checked_at=NOW + timedelta(hours=2),
        next_check_at=NOW + timedelta(hours=26),
        had_results=True,
        empty_streak=0,
        empty_alert_sent=False,
        baseline_at=None,
        baseline_max_numeric_id=None,
    )
    assert database.get_search(search.id).had_results is True

    database.record_search_pass(
        search.id,
        checked_at=NOW + timedelta(hours=3),
        next_check_at=NOW + timedelta(hours=27),
        had_results=False,
        empty_streak=0,
        empty_alert_sent=False,
        baseline_at=None,
        baseline_max_numeric_id=None,
    )
    assert database.get_search(search.id).had_results is True


def test_update_search_errores_y_aplazar(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)

    database.update_search(
        search.id,
        query_text="tintin",
        min_price_cents=1000,
        max_price_cents=2000,
        category="sellos",
        excluded_words="copia, réplica",
        refresh_hours=6,
        now=NOW,
    )
    updated = database.get_search(search.id)
    assert (
        updated.min_price_cents,
        updated.max_price_cents,
        updated.category,
        updated.excluded_words,
        updated.refresh_hours,
    ) == (1000, 2000, "sellos", "copia, réplica", 6)

    database.record_search_error(search.id, "captcha", NOW + timedelta(hours=1))
    after_error = database.get_search(search.id)
    assert after_error.last_error == "captcha"
    assert after_error.next_check_at == NOW + timedelta(hours=1)
    assert after_error.last_checked_at is None

    database.postpone_search(search.id, NOW + timedelta(hours=2))
    after_postpone = database.get_search(search.id)
    assert after_postpone.next_check_at == NOW + timedelta(hours=2)
    assert after_postpone.last_error == "captcha"


def test_update_search_rechaza_duplicado(tmp_path: Path) -> None:
    database = _database(tmp_path)
    _add_search(database, query_text="tintin")
    other = _add_search(database, query_text="tintin", min_price_cents=100)

    # dejarla como está no es un duplicado de sí misma
    database.update_search(
        other.id,
        query_text="tintin",
        min_price_cents=100,
        max_price_cents=None,
        category=None,
        excluded_words="",
        refresh_hours=None,
        now=NOW,
    )
    assert database.get_search(other.id).min_price_cents == 100

    with pytest.raises(ValueError, match="Esa búsqueda ya existe"):
        database.update_search(
            other.id,
            query_text="tintin",
            min_price_cents=None,
            max_price_cents=None,
            category=None,
            excluded_words="",
            refresh_hours=None,
            now=NOW,
        )
    assert database.get_search(other.id).min_price_cents == 100


def test_update_search_cambia_el_texto_y_reinicia_el_punto_de_partida(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    _add_result(database, search, _listing())
    database.record_search_pass(
        search.id,
        checked_at=NOW,
        next_check_at=NOW + timedelta(hours=5),
        had_results=True,
        empty_streak=3,
        empty_alert_sent=True,
        baseline_at=NOW,
        baseline_max_numeric_id=123,
    )
    database.record_search_error(search.id, "captcha", NOW + timedelta(hours=6))

    later = NOW + timedelta(hours=1)
    database.update_search(
        search.id,
        query_text="asterix",
        min_price_cents=None,
        max_price_cents=None,
        category=None,
        excluded_words="",
        refresh_hours=None,
        now=later,
    )

    updated = database.get_search(search.id)
    assert updated.query_text == "asterix"
    assert updated.baseline_at is None
    assert updated.baseline_max_numeric_id is None
    assert updated.had_results is False
    assert updated.empty_streak == 0
    assert updated.empty_alert_sent is False
    assert updated.last_error is None
    assert updated.next_check_at == later
    assert len(database.list_search_results(search.id)) == 1


def test_update_search_con_el_mismo_texto_conserva_el_punto_de_partida(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    database.record_search_pass(
        search.id,
        checked_at=NOW,
        next_check_at=NOW + timedelta(hours=5),
        had_results=True,
        empty_streak=0,
        empty_alert_sent=False,
        baseline_at=NOW,
        baseline_max_numeric_id=123,
    )
    database.record_search_error(search.id, "captcha", NOW + timedelta(hours=6))

    later = NOW + timedelta(hours=1)
    database.update_search(
        search.id,
        query_text="tintin",
        min_price_cents=None,
        max_price_cents=None,
        category=None,
        excluded_words="",
        refresh_hours=None,
        now=later,
    )

    updated = database.get_search(search.id)
    assert updated.query_text == "tintin"
    assert updated.baseline_at == NOW
    assert updated.baseline_max_numeric_id == 123
    assert updated.had_results is True
    assert updated.last_error == "captcha"
    assert updated.next_check_at == NOW + timedelta(hours=6)


def test_update_search_rechaza_texto_vacio_y_duplicado_con_texto_nuevo(tmp_path: Path) -> None:
    database = _database(tmp_path)
    _add_search(database, query_text="tintin")
    other = _add_search(database, query_text="asterix")

    with pytest.raises(ValueError, match="Escribe qué quieres buscar"):
        database.update_search(
            other.id,
            query_text="   ",
            min_price_cents=None,
            max_price_cents=None,
            category=None,
            excluded_words="",
            refresh_hours=None,
            now=NOW,
        )

    with pytest.raises(ValueError, match="Esa búsqueda ya existe"):
        database.update_search(
            other.id,
            query_text="tintin",
            min_price_cents=None,
            max_price_cents=None,
            category=None,
            excluded_words="",
            refresh_hours=None,
            now=NOW,
        )
    assert database.get_search(other.id).query_text == "asterix"


def test_add_search_result_seen_ids_y_duplicado(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)

    result = _add_result(database, search, _listing("706066545", seller="ana", price_cents=1500))
    assert result.listing_id == "706066545"
    assert result.price_cents == 1500
    assert result.seller == "ana"
    assert result.notified_at is None
    assert result.seen_at is None
    assert database.seen_listing_ids(search.id) == {"706066545"}
    assert database.get_search_result(result.id) == result
    assert database.get_search_result(999) is None

    with pytest.raises(ValueError):
        _add_result(database, search, _listing("706066545"))


def test_find_relist_candidate(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    original = _add_result(
        database,
        search,
        _listing("1", title="Tintín: ¡El LOTO azul!", price_cents=1000, seller="ana"),
        first_seen_at=NOW - timedelta(days=1),
    )
    newer = _add_result(
        database,
        search,
        _listing("2", title="TINTIN el loto azul", price_cents=1000, seller="ana"),
        first_seen_at=NOW,
    )
    since = NOW - timedelta(days=30)
    normalized = normalize_title("tintin el loto azul")

    # casa con tildes y mayúsculas distintas, y devuelve el más reciente
    found = database.find_relist_candidate(
        search.id, normalized_title=normalized, price_cents=1000, seller="ana", since=since
    )
    assert found is not None and found.id == newer.id

    # fuera de la ventana no casa
    assert (
        database.find_relist_candidate(
            search.id,
            normalized_title=normalized,
            price_cents=1000,
            seller="ana",
            since=NOW + timedelta(hours=1),
        )
        is None
    )
    # vendedor distinto no casa
    assert (
        database.find_relist_candidate(
            search.id, normalized_title=normalized, price_cents=1000, seller="luis", since=since
        )
        is None
    )
    # vendedor None en uno de los dos sí casa
    assert (
        database.find_relist_candidate(
            search.id, normalized_title=normalized, price_cents=1000, seller=None, since=since
        ).id
        == newer.id
    )
    # precio distinto no casa
    assert (
        database.find_relist_candidate(
            search.id, normalized_title=normalized, price_cents=2000, seller=None, since=since
        )
        is None
    )
    assert original.id != newer.id


def test_find_relist_candidate_candidato_sin_vendedor(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    candidate = _add_result(
        database,
        search,
        _listing("1", title="Tintín: ¡El LOTO azul!", price_cents=1000, seller=None),
        first_seen_at=NOW - timedelta(days=1),
    )

    found = database.find_relist_candidate(
        search.id,
        normalized_title=normalize_title("tintin el loto azul"),
        price_cents=1000,
        seller="ana",
        since=NOW - timedelta(days=30),
    )

    assert found is not None and found.id == candidate.id


def test_pending_notifications_excluye_baseline_filtrados_y_avisados(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    _add_result(database, search, _listing("1"), in_baseline=True)
    _add_result(database, search, _listing("2"), filtered=True)
    pending_a = _add_result(database, search, _listing("3"))
    pending_b = _add_result(database, search, _listing("4"), first_seen_at=NOW + timedelta(hours=1))

    assert [result.id for result in [r for r in database.pending_notifications() if r.search_id == search.id]] == [
        pending_a.id,
        pending_b.id,
    ]
    assert [result.id for result in database.pending_notifications()] == [
        pending_a.id,
        pending_b.id,
    ]

    database.mark_notified([pending_a.id], NOW)
    assert [result.id for result in [r for r in database.pending_notifications() if r.search_id == search.id]] == [pending_b.id]
    database.mark_notified([], NOW)  # no falla


def test_list_search_results_excluye_filtrados_y_ordena(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    older = _add_result(database, search, _listing("1"), first_seen_at=NOW)
    newer = _add_result(database, search, _listing("2"), first_seen_at=NOW + timedelta(hours=1))
    _add_result(database, search, _listing("3"), first_seen_at=NOW + timedelta(hours=2), filtered=True)

    assert [result.id for result in database.list_search_results(search.id)] == [
        newer.id,
        older.id,
    ]
    assert [result.id for result in database.list_search_results(search.id, limit=1)] == [newer.id]


def test_list_recent_results_filtra_contables_tienda_y_tope(tmp_path: Path) -> None:
    database = _database(tmp_path)
    wallapop = _add_search(database, source_id="wallapop", query_text="uno")
    other = _add_search(database, source_id="todocoleccion", query_text="dos")
    first = _add_result(
        database, wallapop, _listing("1"), first_seen_at=NOW
    )
    second = _add_result(
        database, wallapop, _listing("2"), first_seen_at=NOW + timedelta(hours=1)
    )
    third = _add_result(
        database, other, _listing("3"), first_seen_at=NOW + timedelta(hours=2)
    )
    _add_result(database, wallapop, _listing("4"), in_baseline=True)
    _add_result(database, wallapop, _listing("5"), filtered=True)

    assert [r.id for r in database.list_recent_results(limit=10)] == [
        third.id,
        second.id,
        first.id,
    ]
    assert [r.id for r in database.list_recent_results("wallapop", limit=10)] == [
        second.id,
        first.id,
    ]
    assert [r.id for r in database.list_recent_results(limit=1)] == [third.id]


def test_list_recent_results_desempata_por_id_descendente(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    first = _add_result(database, search, _listing("1"), first_seen_at=NOW)
    second = _add_result(database, search, _listing("2"), first_seen_at=NOW)
    assert [r.id for r in database.list_recent_results(limit=10)] == [second.id, first.id]


def test_count_unseen_by_search_cuenta_todas_las_fechas(tmp_path: Path) -> None:
    database = _database(tmp_path)
    first = _add_search(database, query_text="uno")
    second = _add_search(database, query_text="dos")
    empty = _add_search(database, query_text="tres")
    old = _add_result(database, first, _listing("1"), first_seen_at=NOW - timedelta(days=30))
    recent = _add_result(database, first, _listing("2"), first_seen_at=NOW)
    _add_result(database, second, _listing("3"), first_seen_at=NOW)
    _add_result(database, first, _listing("4"), in_baseline=True)
    _add_result(database, first, _listing("5"), filtered=True)
    seen = _add_result(database, first, _listing("6"), first_seen_at=NOW)
    database.mark_result_seen(seen.id, NOW)

    assert database.count_unseen_by_search() == {first.id: 2, second.id: 1}
    assert empty.id not in database.count_unseen_by_search()
    assert old.id and recent.id


def test_mark_result_seen_solo_si_esta_sin_ver_y_sin_error_si_falta(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    result = _add_result(database, search, _listing("1"))
    earlier = NOW + timedelta(minutes=1)
    later = NOW + timedelta(minutes=2)

    database.mark_result_seen(result.id, earlier)
    assert database.get_search_result(result.id).seen_at == earlier
    database.mark_result_seen(result.id, later)
    assert database.get_search_result(result.id).seen_at == earlier
    database.mark_result_seen(999, later)


def test_mark_results_seen_marca_solo_los_dados_y_respeta_anteriores(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    first = _add_result(database, search, _listing("1"))
    second = _add_result(database, search, _listing("2"))
    already = _add_result(database, search, _listing("3"))
    earlier = NOW - timedelta(days=2)
    later = NOW + timedelta(hours=1)
    database.mark_result_seen(already.id, earlier)

    database.mark_results_seen([first.id, already.id, 999], later)
    assert database.get_search_result(first.id).seen_at == later
    assert database.get_search_result(already.id).seen_at == earlier
    assert database.get_search_result(second.id).seen_at is None

    database.mark_results_seen([], later)
    database.mark_results_seen([999], later)
    assert database.get_search_result(second.id).seen_at is None


def test_mark_seen_up_to_respeta_tope_busqueda_y_tienda(tmp_path: Path) -> None:
    database = _database(tmp_path)
    wallapop = _add_search(database, source_id="wallapop", query_text="uno")
    other_wallapop = _add_search(database, source_id="wallapop", query_text="otra")
    todo = _add_search(database, source_id="todocoleccion", query_text="tres")
    first = _add_result(database, wallapop, _listing("1"), first_seen_at=NOW)
    second = _add_result(database, wallapop, _listing("2"), first_seen_at=NOW)
    third = _add_result(database, other_wallapop, _listing("3"), first_seen_at=NOW)
    fourth = _add_result(database, todo, _listing("4"), first_seen_at=NOW)
    already = _add_result(database, wallapop, _listing("5"), first_seen_at=NOW)
    database.mark_result_seen(already.id, NOW)
    at = NOW + timedelta(hours=1)

    database.mark_seen_up_to(second.id, at, search_id=wallapop.id)
    assert database.get_search_result(first.id).seen_at == at
    assert database.get_search_result(second.id).seen_at == at
    assert database.get_search_result(third.id).seen_at is None
    assert database.get_search_result(fourth.id).seen_at is None
    assert database.get_search_result(already.id).seen_at == NOW

    database.mark_seen_up_to(third.id, at, source_id="wallapop")
    assert database.get_search_result(third.id).seen_at == at
    assert database.get_search_result(fourth.id).seen_at is None

    database.mark_seen_up_to(fourth.id, at)
    assert database.get_search_result(fourth.id).seen_at == at


def test_weekly_new_counts_con_ceros(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    now = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
    monday = datetime(2026, 1, 12, 9, 0, tzinfo=timezone.utc)

    _add_result(database, search, _listing("1"), first_seen_at=monday)
    _add_result(database, search, _listing("2"), first_seen_at=monday + timedelta(days=1))
    _add_result(database, search, _listing("3"), first_seen_at=monday, in_baseline=True)
    _add_result(database, search, _listing("4"), first_seen_at=monday, filtered=True)

    assert database.weekly_new_counts(search.id, weeks=3, now=now) == [
        (date(2025, 12, 29), 0),
        (date(2026, 1, 5), 0),
        (date(2026, 1, 12), 2),
    ]


def test_blocked_sellers_global_y_por_busqueda(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    other = _add_search(database, query_text="otra")

    global_block = database.add_blocked_seller("wallapop", "ana", None, NOW)
    scoped_block = database.add_blocked_seller("wallapop", "luis", search.id, NOW)
    assert isinstance(global_block, BlockedSeller)
    assert global_block.search_id is None
    assert scoped_block.search_id == search.id

    assert database.is_seller_blocked("wallapop", "ana", search.id) is True
    assert database.is_seller_blocked("wallapop", "ana", other.id) is True
    assert database.is_seller_blocked("wallapop", "luis", search.id) is True
    assert database.is_seller_blocked("wallapop", "luis", other.id) is False
    assert database.is_seller_blocked("ebay", "ana", None) is False

    with pytest.raises(ValueError):
        database.add_blocked_seller("wallapop", "ana", None, NOW)

    assert [blocked.id for blocked in database.list_blocked_sellers("wallapop")] == [
        global_block.id,
        scoped_block.id,
    ]
    assert len(database.list_blocked_sellers()) == 2

    database.remove_blocked_seller(scoped_block.id)
    assert database.is_seller_blocked("wallapop", "luis", search.id) is False


def test_borrar_busqueda_arrastra_resultados_y_bloqueos(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    _add_result(database, search, _listing("1"))
    database.add_blocked_seller("wallapop", "luis", search.id, NOW)
    database.add_blocked_seller("wallapop", "ana", None, NOW)

    database.delete_search(search.id)

    assert database.get_search(search.id) is None
    assert database.seen_listing_ids(search.id) == set()
    assert database.is_seller_blocked("wallapop", "luis", search.id) is False
    assert database.is_seller_blocked("wallapop", "ana", None) is True


def test_set_item_auction_rearma_aviso_solo_si_cambia(tmp_path: Path) -> None:
    database = _database(tmp_path)
    item = _add_item(database)
    ends = NOW + timedelta(days=1)

    database.set_item_auction(item.id, ends)
    assert database.get_item(item.id).auction_ends_at == ends
    database.mark_auction_alert_sent(item.id)
    assert database.get_item(item.id).auction_alert_sent is True

    database.set_item_auction(item.id, ends)
    assert database.get_item(item.id).auction_alert_sent is True

    database.set_item_auction(item.id, ends + timedelta(hours=1))
    updated = database.get_item(item.id)
    assert updated.auction_alert_sent is False
    assert updated.auction_ends_at == ends + timedelta(hours=1)

    database.mark_auction_alert_sent(item.id)
    database.set_item_auction(item.id, None)
    cleared = database.get_item(item.id)
    assert cleared.auction_ends_at is None
    assert cleared.auction_alert_sent is False


@pytest.mark.parametrize(
    "operation",
    [
        pytest.param(lambda db: db.set_search_active(999, False), id="set_search_active"),
        pytest.param(
            lambda db: db.update_search(
                999,
                query_text="tintin",
                min_price_cents=None,
                max_price_cents=None,
                category=None,
                excluded_words="",
                refresh_hours=None,
                now=NOW,
            ),
            id="update_search",
        ),
        pytest.param(lambda db: db.record_search_error(999, "x", NOW), id="record_search_error"),
        pytest.param(lambda db: db.postpone_search(999, NOW), id="postpone_search"),
        pytest.param(lambda db: db.set_item_auction(999, NOW), id="set_item_auction"),
        pytest.param(lambda db: db.mark_auction_alert_sent(999), id="mark_auction_alert_sent"),
    ],
)
def test_operaciones_de_id_inexistente(
    tmp_path: Path, operation: Callable[[Database], object]
) -> None:
    database = _database(tmp_path)
    with pytest.raises(KeyError):
        operation(database)


# 19. alias por artículo


def test_add_item_con_y_sin_alias(tmp_path: Path) -> None:
    database = _database(tmp_path)
    con = _add_item(database, url="https://a/1", alias="Corto")
    sin = _add_item(database, url="https://a/2")

    assert con.alias == "Corto"
    assert con.display_name == "Corto"
    assert sin.alias is None
    assert sin.display_name == "Artículo"


def test_update_item_settings_cambia_y_borra_alias(tmp_path: Path) -> None:
    database = _database(tmp_path)
    item = _add_item(database, alias="Viejo")
    assert item.alias == "Viejo"

    cambiado = database.update_item_settings(item.id, None, None, None, False, alias="Nuevo")
    assert cambiado.alias == "Nuevo"
    assert database.get_item(item.id).display_name == "Nuevo"

    borrado = database.update_item_settings(item.id, None, None, None, False, None)
    assert borrado.alias is None
    assert database.get_item(item.id).display_name == "Artículo"


def test_list_items_los_nuevos_entran_arriba_y_reordenar_manda(tmp_path: Path) -> None:
    database = _database(tmp_path)
    first = _add_item(database, url="https://a/1", title="Zeta", alias="al")
    second = _add_item(database, url="https://a/2", title="Beta")
    third = _add_item(database, url="https://a/3", title="Alfa")

    assert [item.id for item in database.list_items()] == [third.id, second.id, first.id]

    database.reorder_items("amazon", [first.id, second.id, third.id])

    assert [item.id for item in database.list_items()] == [first.id, second.id, third.id]


def test_migra_una_base_sin_alias(tmp_path: Path) -> None:
    path = tmp_path / "data" / "sin_alias.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE items (
                id INTEGER PRIMARY KEY,
                store_id TEXT NOT NULL,
                url TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                image_url TEXT,
                refresh_hours INTEGER,
                alert_below_cents INTEGER,
                alert_above_cents INTEGER,
                alert_below_fired INTEGER NOT NULL DEFAULT 0,
                alert_above_fired INTEGER NOT NULL DEFAULT 0,
                last_price_cents INTEGER,
                last_available INTEGER,
                last_checked_at TEXT,
                last_error TEXT,
                next_check_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                auction_ends_at TEXT,
                auction_alert_sent INTEGER NOT NULL DEFAULT 0,
                alert_any_change INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        conn.execute(
            "INSERT INTO items (store_id, url, title, next_check_at, created_at) "
            "VALUES ('amazon', 'https://tienda/1', 'Viejo', ?, ?)",
            (NOW.isoformat(), NOW.isoformat()),
        )

    database = Database(path)
    database.init()

    item = database.get_item(1)
    assert item is not None
    assert item.alias is None
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(items)")}
        assert "alias" in columns


def test_migra_anade_position_y_conserva_el_orden_que_se_veia(tmp_path: Path) -> None:
    database = _database(tmp_path)
    _add_item(database, url="https://a/1", store_id="amazon", title="Zeta")
    _add_item(database, url="https://a/2", store_id="amazon", title="alfa")
    _add_item(database, url="https://a/3", store_id="pcc", title="Beta")
    _add_search(database, source_id="wallapop", query_text="uno", now=NOW)
    _add_search(
        database, source_id="wallapop", query_text="dos", now=NOW + timedelta(minutes=1)
    )
    _add_search(database, source_id="todocoleccion", query_text="tres", now=NOW)
    path = tmp_path / "data" / "test.db"
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE items DROP COLUMN position")
        conn.execute("ALTER TABLE searches DROP COLUMN position")
        conn.execute("PRAGMA user_version = 4")

    database = Database(path)
    database.init()

    assert [(item.store_id, item.title) for item in database.list_items()] == [
        ("amazon", "alfa"),
        ("amazon", "Zeta"),
        ("pcc", "Beta"),
    ]
    searches = database.list_searches()
    assert [s.query_text for s in searches if s.source_id == "wallapop"] == ["dos", "uno"]
    assert [s.query_text for s in searches if s.source_id == "todocoleccion"] == ["tres"]
    with sqlite3.connect(path) as conn:
        items = dict(conn.execute("SELECT title, position FROM items"))
        positions = dict(conn.execute("SELECT query_text, position FROM searches"))
    assert items == {"alfa": 0, "Zeta": 1, "Beta": 0}
    assert positions == {"dos": 0, "uno": 1, "tres": 0}


# 20. omitir resubidos por búsqueda


def test_add_y_update_search_guardan_suppress_relists(tmp_path: Path) -> None:
    database = _database(tmp_path)
    plain = _add_search(database)
    flagged = _add_search(database, query_text="asterix", suppress_relists=True)
    assert plain.suppress_relists is False
    assert flagged.suppress_relists is True

    filters = dict(
        min_price_cents=None,
        max_price_cents=None,
        category=None,
        excluded_words="",
        refresh_hours=None,
    )
    database.update_search(plain.id, query_text=plain.query_text, now=NOW, suppress_relists=True, **filters)
    database.update_search(flagged.id, query_text=flagged.query_text, now=NOW, **filters)

    assert database.get_search(plain.id).suppress_relists is True
    assert database.get_search(flagged.id).suppress_relists is False


def _old_database_without_column(tmp_path: Path, global_value: str | None) -> Path:
    """Base con dos búsquedas, sin la columna nueva y con el ajuste global indicado."""
    database = _database(tmp_path)
    _add_search(database)
    _add_search(database, query_text="asterix")
    if global_value is not None:
        database.set_setting("suppress_relists", global_value)
    path = tmp_path / "data" / "test.db"
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE searches DROP COLUMN suppress_relists")
    return path


def test_migra_ajuste_global_suppress_relists_a_cada_busqueda(tmp_path: Path) -> None:
    path = _old_database_without_column(tmp_path, "1")

    database = Database(path)
    database.init()

    assert [s.suppress_relists for s in database.list_searches()] == [True, True]
    assert database.get_setting("suppress_relists") is None


def test_migra_sin_ajuste_global_deja_las_busquedas_apagadas(tmp_path: Path) -> None:
    path = _old_database_without_column(tmp_path, None)

    database = Database(path)
    database.init()

    assert [s.suppress_relists for s in database.list_searches()] == [False, False]


def test_migra_ajuste_global_apagado_borra_la_fila(tmp_path: Path) -> None:
    path = _old_database_without_column(tmp_path, "0")

    database = Database(path)
    database.init()

    assert [s.suppress_relists for s in database.list_searches()] == [False, False]
    assert database.get_setting("suppress_relists") is None


def test_set_search_suppress_relists_y_refresh_hours(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)

    database.set_search_suppress_relists(search.id, True)
    database.set_search_refresh_hours(search.id, 8)
    stored = database.get_search(search.id)
    assert stored.suppress_relists is True
    assert stored.refresh_hours == 8
    assert stored.next_check_at == search.next_check_at

    database.set_search_suppress_relists(search.id, False)
    database.set_search_refresh_hours(search.id, None)
    stored = database.get_search(search.id)
    assert stored.suppress_relists is False
    assert stored.refresh_hours is None

    with pytest.raises(KeyError):
        database.set_search_suppress_relists(999, True)
    with pytest.raises(KeyError):
        database.set_search_refresh_hours(999, 8)


def test_set_source_suppress_relists_solo_toca_esa_tienda(tmp_path: Path) -> None:
    database = _database(tmp_path)
    first = _add_search(database, source_id="wallapop", query_text="tintin")
    second = _add_search(database, source_id="wallapop", query_text="asterix")
    other = _add_search(database, source_id="todocoleccion", query_text="tintin")

    assert database.set_source_suppress_relists("wallapop", True) == 2

    assert database.get_search(first.id).suppress_relists is True
    assert database.get_search(second.id).suppress_relists is True
    assert database.get_search(other.id).suppress_relists is False
    assert database.set_source_suppress_relists("ebay", True) == 0


def test_delete_seller_data_borra_solo_ebay_sin_distinguir_mayusculas(tmp_path: Path) -> None:
    database = _database(tmp_path)
    ebay = _add_search(database, source_id="ebay", query_text="uno")
    otra = _add_search(database, source_id="wallapop", query_text="dos")
    _add_result(database, ebay, _listing("1", seller="TEST_USER"))
    _add_result(database, ebay, _listing("2", seller="ma8vp1jySJC"))
    _add_result(database, ebay, _listing("3", seller="otro"))
    _add_result(database, otra, _listing("4", seller="test_user"))
    database.add_blocked_seller("ebay", "Test_User", None, NOW)
    database.add_blocked_seller("ebay", "ma8vp1jySJC", ebay.id, NOW)
    database.add_blocked_seller("wallapop", "test_user", None, NOW)
    item = _add_item(database)

    borradas = database.delete_seller_data("ebay", ["test_user", "MA8VP1JYSJC"])

    assert borradas == 4
    assert [r.listing_id for r in database.list_search_results(ebay.id)] == ["3"]
    assert [r.listing_id for r in database.list_search_results(otra.id)] == ["4"]
    assert [(b.source_id, b.seller) for b in database.list_blocked_sellers()] == [
        ("wallapop", "test_user")
    ]
    assert database.get_item(item.id) == item


def test_delete_seller_data_sin_nombres_no_borra_nada(tmp_path: Path) -> None:
    database = _database(tmp_path)
    ebay = _add_search(database, source_id="ebay", query_text="uno")
    _add_result(database, ebay, _listing("1", seller="test_user"))
    database.add_blocked_seller("ebay", "test_user", None, NOW)

    assert database.delete_seller_data("ebay", []) == 0
    assert len(database.list_search_results(ebay.id)) == 1
    assert len(database.list_blocked_sellers()) == 1


# 21. palabras excluidas sobre los resultados guardados


def _update_search_filters(
    database: Database,
    search: Search,
    *,
    excluded_words: str,
    min_price_cents: int | None = None,
    max_price_cents: int | None = None,
    now: datetime = NOW,
) -> int:
    return database.update_search(
        search.id,
        query_text=search.query_text,
        min_price_cents=min_price_cents,
        max_price_cents=max_price_cents,
        category=search.category,
        excluded_words=excluded_words,
        refresh_hours=search.refresh_hours,
        now=now,
    )


def test_update_search_oculta_normales_y_del_punto_de_partida(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    normal = _add_result(database, search, _listing("1", title="Tintín copia"))
    baseline = _add_result(
        database, search, _listing("2", title="Tintín copia"), in_baseline=True
    )

    hidden = _update_search_filters(database, search, excluded_words="copia")

    assert hidden == 2
    assert database.get_search_result(normal.id).filtered is True
    assert database.get_search_result(baseline.id).filtered is True


def test_update_search_no_toca_otra_busqueda_ni_los_que_no_casan(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    other = _add_search(database, query_text="otra")
    outside = _add_result(database, other, _listing("1", title="Tintín copia"))
    kept = _add_result(database, search, _listing("2", title="Tintín azul"))
    hit = _add_result(database, search, _listing("3", title="Tintín copia"))

    hidden = _update_search_filters(database, search, excluded_words="copia")

    assert hidden == 1
    assert database.get_search_result(hit.id).filtered is True
    assert database.get_search_result(outside.id).filtered is False
    assert database.get_search_result(kept.id).filtered is False


def test_update_search_casa_sin_mayusculas_tildes_y_solo_palabra_completa(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    upper = _add_result(database, search, _listing("1", title="TINTIN COPIA"))
    accented = _add_result(database, search, _listing("2", title="Tintín réplica"))
    partial = _add_result(database, search, _listing("3", title="Tintín replicado"))
    other_word = _add_result(database, search, _listing("4", title="Tintín copiado"))

    hidden = _update_search_filters(database, search, excluded_words="copia, réplica")

    assert hidden == 2
    assert database.get_search_result(upper.id).filtered is True
    assert database.get_search_result(accented.id).filtered is True
    assert database.get_search_result(partial.id).filtered is False
    assert database.get_search_result(other_word.id).filtered is False


def test_resultado_oculto_desaparece_de_listados_contadores_y_correo(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    hidden = _add_result(database, search, _listing("1", title="Tintín copia"))
    visible = _add_result(database, search, _listing("2", title="Tintín azul"))

    _update_search_filters(database, search, excluded_words="copia")

    assert [r.id for r in database.list_search_results(search.id)] == [visible.id]
    assert [r.id for r in database.list_recent_results(limit=10)] == [visible.id]
    assert database.count_unseen_by_search() == {search.id: 1}
    assert [r.id for r in [r for r in database.pending_notifications() if r.search_id == search.id]] == [visible.id]
    assert [r.id for r in database.pending_notifications()] == [visible.id]
    assert database.get_search_result(hidden.id).filtered is True


def test_update_search_quitar_palabra_devuelve_sin_quedar_pendiente_de_correo(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    result = _add_result(database, search, _listing("1", title="Tintín copia"))
    _update_search_filters(database, search, excluded_words="copia")
    assert database.get_search_result(result.id).filtered is True

    later = NOW + timedelta(hours=1)
    hidden = _update_search_filters(database, search, excluded_words="", now=later)

    restored = database.get_search_result(result.id)
    assert hidden == 0
    assert restored.filtered is False
    assert restored.notified_at == later
    assert [r.id for r in database.list_search_results(search.id)] == [result.id]
    assert [r for r in database.pending_notifications() if r.search_id == search.id] == []


def test_update_search_no_devuelve_si_sigue_casando_con_una_palabra_nueva(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    result = _add_result(database, search, _listing("1", title="Tintín copia rara"))
    _update_search_filters(database, search, excluded_words="copia")

    _update_search_filters(database, search, excluded_words="rara")

    assert database.get_search_result(result.id).filtered is True


def test_update_search_no_devuelve_fuera_de_precio_ni_vendedor_bloqueado(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    cheap = _add_result(
        database, search, _listing("1", title="Tintín copia barato", price_cents=500)
    )
    expensive = _add_result(
        database, search, _listing("2", title="Tintín copia caro", price_cents=50000)
    )
    blocked = _add_result(
        database,
        search,
        _listing("3", title="Tintín copia pepe", price_cents=1000, seller="pepe"),
    )
    good = _add_result(
        database,
        search,
        _listing("4", title="Tintín copia bueno", price_cents=1000, seller="ana"),
    )
    _update_search_filters(database, search, excluded_words="copia")
    database.add_blocked_seller(search.source_id, "pepe", search.id, NOW)

    hidden = _update_search_filters(
        database,
        search,
        excluded_words="",
        min_price_cents=1000,
        max_price_cents=10000,
    )

    assert hidden == 0
    assert database.get_search_result(good.id).filtered is False
    assert database.get_search_result(cheap.id).filtered is True
    assert database.get_search_result(expensive.id).filtered is True
    assert database.get_search_result(blocked.id).filtered is True


def test_update_search_vuelve_a_ocultar_al_guardar_aunque_no_cambien_las_palabras(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    search = _add_search(database, excluded_words="copia")
    added = _add_result(database, search, _listing("1", title="Tintín copia"))

    hidden = _update_search_filters(database, search, excluded_words="copia")

    assert hidden == 1
    assert database.get_search_result(added.id).filtered is True


def test_update_search_no_devuelve_lo_oculto_por_otro_motivo(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    other = _add_result(database, search, _listing("1", title="Tintín raro"), filtered=True)
    _update_search_filters(database, search, excluded_words="copia")

    _update_search_filters(database, search, excluded_words="")

    assert database.get_search_result(other.id).filtered is True


def test_update_search_no_devuelve_vendedor_bloqueado_en_toda_la_tienda(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    blocked = _add_result(
        database, search, _listing("1", title="Tintín copia", seller="pepe")
    )
    _update_search_filters(database, search, excluded_words="copia")
    database.add_blocked_seller(search.source_id, "pepe", None, NOW)

    _update_search_filters(database, search, excluded_words="")

    assert database.get_search_result(blocked.id).filtered is True


def test_update_search_al_devolver_conserva_la_fecha_del_correo(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    result = _add_result(database, search, _listing("1", title="Tintín copia"))
    database.mark_notified([result.id], NOW)
    _update_search_filters(database, search, excluded_words="copia")

    _update_search_filters(
        database, search, excluded_words="", now=NOW + timedelta(hours=1)
    )

    assert database.get_search_result(result.id).notified_at == NOW


# 22. correcciones de la revisión previa (paquete A)


def test_init_deja_la_base_y_sus_wal_en_0600(tmp_path: Path) -> None:
    path = tmp_path / "data" / "permisos.db"
    database = Database(path)
    database.init()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    holder = sqlite3.connect(path)
    try:
        holder.execute("PRAGMA journal_mode = WAL")
        holder.execute("CREATE TABLE extra (x INTEGER)")
        holder.commit()
        database.init()
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(f"{path}{suffix}")
            if candidate.exists():
                assert stat.S_IMODE(candidate.stat().st_mode) == 0o600
    finally:
        holder.close()


def test_update_item_settings_rearma_solo_el_umbral_que_cambia(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    item = _add_item(database)
    database.update_item_settings(item.id, None, 1000, 2000, False, None)
    database.set_alert_fired(item.id, below=True, above=True)

    same_and_refresh = database.update_item_settings(
        item.id, 6, 1000, 2000, False, None
    )
    assert same_and_refresh.alert_below_fired is True
    assert same_and_refresh.alert_above_fired is True

    only_below = database.update_item_settings(item.id, 6, 1500, 2000, False, None)
    assert only_below.alert_below_fired is False
    assert only_below.alert_above_fired is True

    database.set_alert_fired(item.id, below=True, above=True)
    only_above = database.update_item_settings(item.id, 6, 1500, 2500, False, None)
    assert only_above.alert_below_fired is True
    assert only_above.alert_above_fired is False


def test_create_first_user_solo_crea_el_primero(tmp_path: Path) -> None:
    database = _database(tmp_path)
    user = database.create_first_user("ana", "hash1", NOW)
    assert user.username == "ana"
    assert database.count_users() == 1
    with pytest.raises(DuplicateUser):
        database.create_first_user("luis", "hash2", NOW)
    assert database.count_users() == 1
    assert database.get_user_by_name("ana") == user


def test_create_first_user_con_hilos_deja_un_usuario(tmp_path: Path) -> None:
    database = _database(tmp_path)
    barrier = threading.Barrier(8)
    outcomes: list[str] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        barrier.wait()
        try:
            database.create_first_user(f"u{index}", "hash", NOW)
            result = "ok"
        except DuplicateUser:
            result = "dup"
        with lock:
            outcomes.append(result)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert outcomes.count("ok") == 1
    assert outcomes.count("dup") == 7
    assert database.count_users() == 1


def test_close_sessions_sube_el_epoch(tmp_path: Path) -> None:
    database = _database(tmp_path)
    user = database.create_user("ana", "hash", NOW)
    assert user.session_epoch == 0
    database.close_sessions(user.id)
    assert database.get_user(user.id).session_epoch == 1
    database.close_sessions(user.id)
    assert database.get_user(user.id).session_epoch == 2


def test_migra_busquedas_sin_incomplete_passes(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    path = tmp_path / "data" / "test.db"
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE searches DROP COLUMN incomplete_passes")
        conn.execute("PRAGMA user_version = 6")

    database = Database(path)
    database.init()
    migrated = database.get_search(search.id)
    assert migrated is not None
    assert migrated.incomplete_passes == 0
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(searches)")}
        assert "incomplete_passes" in columns
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7


def test_record_search_pass_guarda_incomplete_passes(tmp_path: Path) -> None:
    database = _database(tmp_path)
    search = _add_search(database)
    database.record_search_pass(
        search.id,
        checked_at=NOW,
        next_check_at=NOW + timedelta(hours=1),
        had_results=True,
        empty_streak=0,
        empty_alert_sent=False,
        baseline_at=None,
        baseline_max_numeric_id=None,
        incomplete_passes=2,
    )
    assert database.get_search(search.id).incomplete_passes == 2

    database.record_search_pass(
        search.id,
        checked_at=NOW + timedelta(hours=1),
        next_check_at=NOW + timedelta(hours=2),
        had_results=True,
        empty_streak=0,
        empty_alert_sent=False,
        baseline_at=None,
        baseline_max_numeric_id=None,
    )
    assert database.get_search(search.id).incomplete_passes == 0


@pytest.mark.parametrize(
    ("initial", "updated", "resets"),
    [
        ({"category": "sellos"}, {"category": "libros"}, True),
        ({"min_price_cents": 1000}, {"min_price_cents": 500}, True),
        ({"min_price_cents": 1000}, {"min_price_cents": None}, True),
        ({"max_price_cents": 2000}, {"max_price_cents": 3000}, True),
        ({"max_price_cents": 2000}, {"max_price_cents": None}, True),
        ({"min_price_cents": 1000}, {"min_price_cents": 1500}, False),
        ({"max_price_cents": 2000}, {"max_price_cents": 1800}, False),
        ({}, {"min_price_cents": 500}, False),
        ({}, {"max_price_cents": 1500}, False),
        ({"category": "sellos"}, {"category": "sellos"}, False),
    ],
)
def test_update_search_reinicia_punto_de_partida_al_ampliar(
    tmp_path: Path, initial: dict[str, object], updated: dict[str, object], resets: bool
) -> None:
    database = _database(tmp_path)
    search = _add_search(database, **initial)
    database.record_search_pass(
        search.id,
        checked_at=NOW,
        next_check_at=NOW + timedelta(hours=5),
        had_results=True,
        empty_streak=2,
        empty_alert_sent=True,
        baseline_at=NOW,
        baseline_max_numeric_id=123,
        incomplete_passes=2,
    )
    database.record_search_error(search.id, "previo", NOW + timedelta(hours=6))
    later = NOW + timedelta(hours=1)
    values: dict[str, object] = {
        "min_price_cents": None,
        "max_price_cents": None,
        "category": search.category,
    }
    values.update(updated)
    database.update_search(
        search.id,
        query_text=search.query_text,
        min_price_cents=values["min_price_cents"],
        max_price_cents=values["max_price_cents"],
        category=values["category"],
        excluded_words="",
        refresh_hours=None,
        now=later,
    )
    stored = database.get_search(search.id)
    if resets:
        assert stored.baseline_at is None
        assert stored.baseline_max_numeric_id is None
        assert stored.incomplete_passes == 0
        assert stored.had_results is False
        assert stored.empty_streak == 0
        assert stored.empty_alert_sent is False
        assert stored.last_error is None
        assert stored.next_check_at == later
    else:
        assert stored.baseline_at == NOW
        assert stored.baseline_max_numeric_id == 123
        assert stored.incomplete_passes == 2
        assert stored.had_results is True
        assert stored.empty_streak == 2
        assert stored.empty_alert_sent is True
        assert stored.last_error == "previo"
        assert stored.next_check_at == NOW + timedelta(hours=6)


def test_set_item_auction_solo_rearma_si_pasa_de_diez_minutos(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    item = _add_item(database)
    ends = NOW + timedelta(days=1)

    database.mark_auction_alert_sent(item.id)
    database.set_item_auction(item.id, ends)
    created = database.get_item(item.id)
    assert created.auction_ends_at == ends
    assert created.auction_alert_sent is False

    database.mark_auction_alert_sent(item.id)
    shifted = ends + timedelta(minutes=5)
    database.set_item_auction(item.id, shifted)
    updated = database.get_item(item.id)
    assert updated.auction_ends_at == shifted
    assert updated.auction_alert_sent is True

    exact = ends + timedelta(minutes=10)
    database.set_item_auction(item.id, exact)
    still = database.get_item(item.id)
    assert still.auction_ends_at == exact
    assert still.auction_alert_sent is True

    beyond = exact + timedelta(minutes=10, seconds=1)
    database.set_item_auction(item.id, beyond)
    rearmed = database.get_item(item.id)
    assert rearmed.auction_ends_at == beyond
    assert rearmed.auction_alert_sent is False
