"""Esquema SQLite y operaciones de lectura y escritura de Rastro."""

import contextlib
import logging
import os
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from rastro.searches.base import (
    Listing,
    SearchQuery,
    normalize_title,
    parse_excluded_words,
    price_in_range,
    title_has_excluded,
)

# Claves de la tabla `settings`.
SETTING_SMTP_USER = "smtp_user"
SETTING_SMTP_APP_PASSWORD = "smtp_app_password"
SETTING_ALERT_TO = "alert_to"
SETTING_DEFAULT_REFRESH_HOURS = "default_refresh_hours"
SETTING_HEARTBEAT_AT = "heartbeat_at"

_log = logging.getLogger(__name__)

EVENT_LEVELS = ("info", "warning", "error")
SCHEMA_VERSION = 7
BUSY_TIMEOUT_MS = 5000
AUCTION_REARM_MARGIN = timedelta(minutes=10)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    session_epoch INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS items (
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
    alert_any_change INTEGER NOT NULL DEFAULT 0,
    alias TEXT,
    position INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS readings (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    taken_at TEXT NOT NULL,
    price_cents INTEGER,
    available INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS readings_item_time ON readings(item_id, taken_at);

CREATE TABLE IF NOT EXISTS store_state (
    store_id TEXT PRIMARY KEY,
    backoff_step INTEGER NOT NULL DEFAULT 0,
    blocked_until TEXT,
    last_ok_at TEXT,
    last_error TEXT,
    last_block_at TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    level TEXT NOT NULL,
    store_id TEXT,
    item_id INTEGER,
    message TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    store_id TEXT NOT NULL,
    route TEXT NOT NULL,
    url TEXT NOT NULL,
    outcome TEXT NOT NULL,
    status INTEGER,
    elapsed_ms INTEGER NOT NULL,
    session_age_seconds INTEGER NOT NULL,
    cookie_count INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS requests_at ON requests(at);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS searches (
    id INTEGER PRIMARY KEY,
    source_id TEXT NOT NULL,
    query_text TEXT NOT NULL,
    min_price_cents INTEGER,
    max_price_cents INTEGER,
    category TEXT,
    excluded_words TEXT NOT NULL DEFAULT '',
    refresh_hours INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    baseline_at TEXT,
    baseline_max_numeric_id INTEGER,
    incomplete_passes INTEGER NOT NULL DEFAULT 0,
    had_results INTEGER NOT NULL DEFAULT 0,
    empty_streak INTEGER NOT NULL DEFAULT 0,
    empty_alert_sent INTEGER NOT NULL DEFAULT 0,
    last_checked_at TEXT,
    last_error TEXT,
    next_check_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    suppress_relists INTEGER NOT NULL DEFAULT 0,
    position INTEGER NOT NULL DEFAULT 0,
    UNIQUE (source_id, query_text, min_price_cents, max_price_cents, category)
);

CREATE TABLE IF NOT EXISTS search_results (
    id INTEGER PRIMARY KEY,
    search_id INTEGER NOT NULL REFERENCES searches(id) ON DELETE CASCADE,
    listing_id TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    price_cents INTEGER,
    image_url TEXT,
    seller TEXT,
    is_auction INTEGER NOT NULL,
    auction_ends_at TEXT,
    listed_at TEXT,
    numeric_id INTEGER,
    first_seen_at TEXT NOT NULL,
    in_baseline INTEGER NOT NULL,
    relist_of INTEGER REFERENCES search_results(id) ON DELETE SET NULL,
    reappeared INTEGER NOT NULL DEFAULT 0,
    filtered INTEGER NOT NULL DEFAULT 0,
    notified_at TEXT,
    seen_at TEXT,
    UNIQUE (search_id, listing_id)
);

CREATE INDEX IF NOT EXISTS search_results_search_time
    ON search_results(search_id, first_seen_at);

CREATE INDEX IF NOT EXISTS searches_next_check ON searches(next_check_at);

CREATE TABLE IF NOT EXISTS blocked_sellers (
    id INTEGER PRIMARY KEY,
    source_id TEXT NOT NULL,
    seller TEXT NOT NULL,
    search_id INTEGER REFERENCES searches(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS blocked_sellers_unique
    ON blocked_sellers(source_id, seller, COALESCE(search_id, 0));
"""


@dataclass(frozen=True)
class User:
    """Usuario del portal."""

    id: int
    username: str
    password_hash: str
    created_at: datetime
    # Generación de las cookies de sesión: al cambiar la contraseña sube y
    # todas las cookies emitidas antes dejan de valer.
    session_epoch: int = 0


@dataclass(frozen=True)
class Item:
    """Artículo monitorizado."""

    id: int
    store_id: str
    url: str
    title: str
    image_url: str | None
    refresh_hours: int | None
    alert_below_cents: int | None
    alert_above_cents: int | None
    alert_below_fired: bool
    alert_above_fired: bool
    last_price_cents: int | None
    last_available: bool | None
    last_checked_at: datetime | None
    last_error: str | None
    next_check_at: datetime
    created_at: datetime
    auction_ends_at: datetime | None = None
    auction_alert_sent: bool = False
    alert_any_change: bool = False
    alias: str | None = None

    @property
    def has_alias(self) -> bool:
        """True si el alias tiene algún carácter que no sea espacio."""
        return self.alias is not None and bool(self.alias.strip())

    @property
    def display_name(self) -> str:
        """Alias si tiene contenido; si no, el título de la tienda."""
        return self.alias if self.has_alias else self.title


@dataclass(frozen=True)
class Reading:
    """Una medición de precio de un artículo."""

    id: int
    item_id: int
    taken_at: datetime
    price_cents: int | None
    available: bool


@dataclass(frozen=True)
class ItemStats:
    """Resumen de las lecturas de un artículo."""

    count: int
    min_cents: int | None
    max_cents: int | None
    avg_cents: int | None
    first_at: datetime | None


@dataclass(frozen=True)
class StoreState:
    """Estado de bloqueo y retroceso de una tienda."""

    store_id: str
    backoff_step: int
    blocked_until: datetime | None
    last_ok_at: datetime | None
    last_error: str | None
    last_block_at: datetime | None


@dataclass(frozen=True)
class Event:
    """Entrada del registro de actividad."""

    id: int
    at: datetime
    level: str
    store_id: str | None
    item_id: int | None
    message: str


@dataclass(frozen=True)
class RequestLog:
    """Una petición de red registrada: resultado, coste y estado de las cookies."""

    at: datetime
    store_id: str
    route: str
    url: str
    outcome: str
    status: int | None
    elapsed_ms: int
    session_age_seconds: int
    cookie_count: int


@dataclass(frozen=True)
class Search:
    """Una búsqueda guardada por el usuario para vigilar una tienda."""

    id: int
    source_id: str
    query_text: str
    min_price_cents: int | None
    max_price_cents: int | None
    category: str | None
    excluded_words: str
    refresh_hours: int | None
    active: bool
    baseline_at: datetime | None
    baseline_max_numeric_id: int | None
    had_results: bool
    empty_streak: int
    empty_alert_sent: bool
    last_checked_at: datetime | None
    last_error: str | None
    next_check_at: datetime
    created_at: datetime
    suppress_relists: bool = False
    incomplete_passes: int = 0


@dataclass(frozen=True)
class SearchResult:
    """Un resultado visto en una búsqueda guardada."""

    id: int
    search_id: int
    listing_id: str
    title: str
    url: str
    price_cents: int | None
    image_url: str | None
    seller: str | None
    is_auction: bool
    auction_ends_at: datetime | None
    listed_at: datetime | None
    numeric_id: int | None
    first_seen_at: datetime
    in_baseline: bool
    relist_of: int | None
    reappeared: bool
    filtered: bool
    notified_at: datetime | None
    seen_at: datetime | None


@dataclass(frozen=True)
class BlockedSeller:
    """Un vendedor bloqueado, global para la tienda o para una búsqueda."""

    id: int
    source_id: str
    seller: str
    search_id: int | None
    created_at: datetime


class DuplicateItem(Exception):
    """Ya existe un artículo con esa URL."""


class DuplicateUser(Exception):
    """Ya existe un usuario con ese nombre."""


def _to_text(value: datetime) -> str:
    """Valida que la fecha lleve zona y la guarda en UTC como texto ISO."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"La fecha debe llevar zona horaria: {value!r}")
    return value.astimezone(timezone.utc).isoformat()


def _to_datetime(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _to_optional_datetime(text: str | None) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text)


def widens_price_range(
    old_min: int | None,
    old_max: int | None,
    new_min: int | None,
    new_max: int | None,
) -> bool:
    """True si el rango nuevo admite más precios que el anterior."""
    min_wider = (old_min is not None and new_min is None) or (
        old_min is not None and new_min is not None and new_min < old_min
    )
    max_wider = (old_max is not None and new_max is None) or (
        old_max is not None and new_max is not None and new_max > old_max
    )
    return min_wider or max_wider


def _restrict_file(path: Path) -> None:
    """Deja el fichero en 0600; si el sistema de ficheros no lo admite, avisa y sigue."""
    if not path.exists():
        return
    try:
        os.chmod(path, 0o600)
    except OSError as exc:
        _log.warning("No se pudieron cerrar los permisos de %s: %s", path, exc)


def _user(row: sqlite3.Row) -> User:
    return User(
        id=row["id"],
        username=row["username"],
        password_hash=row["password_hash"],
        created_at=_to_datetime(row["created_at"]),
        session_epoch=row["session_epoch"],
    )


def _item(row: sqlite3.Row) -> Item:
    return Item(
        id=row["id"],
        store_id=row["store_id"],
        url=row["url"],
        title=row["title"],
        image_url=row["image_url"],
        refresh_hours=row["refresh_hours"],
        alert_below_cents=row["alert_below_cents"],
        alert_above_cents=row["alert_above_cents"],
        alert_below_fired=bool(row["alert_below_fired"]),
        alert_above_fired=bool(row["alert_above_fired"]),
        last_price_cents=row["last_price_cents"],
        last_available=None if row["last_available"] is None else bool(row["last_available"]),
        last_checked_at=_to_optional_datetime(row["last_checked_at"]),
        last_error=row["last_error"],
        next_check_at=_to_datetime(row["next_check_at"]),
        created_at=_to_datetime(row["created_at"]),
        auction_ends_at=_to_optional_datetime(row["auction_ends_at"]),
        auction_alert_sent=bool(row["auction_alert_sent"]),
        alert_any_change=bool(row["alert_any_change"]),
        alias=row["alias"],
    )


def _reading(row: sqlite3.Row) -> Reading:
    return Reading(
        id=row["id"],
        item_id=row["item_id"],
        taken_at=_to_datetime(row["taken_at"]),
        price_cents=row["price_cents"],
        available=bool(row["available"]),
    )


def _event(row: sqlite3.Row) -> Event:
    return Event(
        id=row["id"],
        at=_to_datetime(row["at"]),
        level=row["level"],
        store_id=row["store_id"],
        item_id=row["item_id"],
        message=row["message"],
    )


def _request_log(row: sqlite3.Row) -> RequestLog:
    return RequestLog(
        at=_to_datetime(row["at"]),
        store_id=row["store_id"],
        route=row["route"],
        url=row["url"],
        outcome=row["outcome"],
        status=row["status"],
        elapsed_ms=row["elapsed_ms"],
        session_age_seconds=row["session_age_seconds"],
        cookie_count=row["cookie_count"],
    )


def _search(row: sqlite3.Row) -> Search:
    return Search(
        id=row["id"],
        source_id=row["source_id"],
        query_text=row["query_text"],
        min_price_cents=row["min_price_cents"],
        max_price_cents=row["max_price_cents"],
        category=row["category"],
        excluded_words=row["excluded_words"],
        refresh_hours=row["refresh_hours"],
        active=bool(row["active"]),
        baseline_at=_to_optional_datetime(row["baseline_at"]),
        baseline_max_numeric_id=row["baseline_max_numeric_id"],
        had_results=bool(row["had_results"]),
        empty_streak=row["empty_streak"],
        empty_alert_sent=bool(row["empty_alert_sent"]),
        last_checked_at=_to_optional_datetime(row["last_checked_at"]),
        last_error=row["last_error"],
        next_check_at=_to_datetime(row["next_check_at"]),
        created_at=_to_datetime(row["created_at"]),
        suppress_relists=bool(row["suppress_relists"]),
        incomplete_passes=row["incomplete_passes"],
    )


def _search_result(row: sqlite3.Row) -> SearchResult:
    return SearchResult(
        id=row["id"],
        search_id=row["search_id"],
        listing_id=row["listing_id"],
        title=row["title"],
        url=row["url"],
        price_cents=row["price_cents"],
        image_url=row["image_url"],
        seller=row["seller"],
        is_auction=bool(row["is_auction"]),
        auction_ends_at=_to_optional_datetime(row["auction_ends_at"]),
        listed_at=_to_optional_datetime(row["listed_at"]),
        numeric_id=row["numeric_id"],
        first_seen_at=_to_datetime(row["first_seen_at"]),
        in_baseline=bool(row["in_baseline"]),
        relist_of=row["relist_of"],
        reappeared=bool(row["reappeared"]),
        filtered=bool(row["filtered"]),
        notified_at=_to_optional_datetime(row["notified_at"]),
        seen_at=_to_optional_datetime(row["seen_at"]),
    )


def _blocked_seller(row: sqlite3.Row) -> BlockedSeller:
    return BlockedSeller(
        id=row["id"],
        source_id=row["source_id"],
        seller=row["seller"],
        search_id=row["search_id"],
        created_at=_to_datetime(row["created_at"]),
    )


def _store_state(row: sqlite3.Row) -> StoreState:
    return StoreState(
        store_id=row["store_id"],
        backoff_step=row["backoff_step"],
        blocked_until=_to_optional_datetime(row["blocked_until"]),
        last_ok_at=_to_optional_datetime(row["last_ok_at"]),
        last_error=row["last_error"],
        last_block_at=_to_optional_datetime(row["last_block_at"]),
    )


class Database:
    """Acceso a la base SQLite; abre una conexión por operación pública."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self._path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def init(self) -> None:
        """Crea la carpeta padre y el esquema; se puede llamar varias veces.

        Una base v1 sin `last_block_at` se migra al abrir, conservando sus filas.
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(_SCHEMA)
            self._migrate(connection)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        for suffix in ("", "-wal", "-shm"):
            _restrict_file(Path(f"{self._path}{suffix}"))

    def _migrate(self, connection: sqlite3.Connection) -> None:
        user_columns = {row["name"] for row in connection.execute("PRAGMA table_info(users)")}
        if "session_epoch" not in user_columns:
            connection.execute(
                "ALTER TABLE users ADD COLUMN session_epoch INTEGER NOT NULL DEFAULT 0"
            )
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(store_state)")
        }
        if "last_block_at" not in columns:
            connection.execute("ALTER TABLE store_state ADD COLUMN last_block_at TEXT")
        item_columns = {row["name"] for row in connection.execute("PRAGMA table_info(items)")}
        if "auction_ends_at" not in item_columns:
            connection.execute("ALTER TABLE items ADD COLUMN auction_ends_at TEXT")
        if "auction_alert_sent" not in item_columns:
            connection.execute(
                "ALTER TABLE items ADD COLUMN auction_alert_sent INTEGER NOT NULL DEFAULT 0"
            )
        if "alert_any_change" not in item_columns:
            connection.execute(
                "ALTER TABLE items ADD COLUMN alert_any_change INTEGER NOT NULL DEFAULT 0"
            )
        if "alias" not in item_columns:
            connection.execute("ALTER TABLE items ADD COLUMN alias TEXT")
        item_columns = {row["name"] for row in connection.execute("PRAGMA table_info(items)")}
        if "position" not in item_columns:
            connection.execute(
                "ALTER TABLE items ADD COLUMN position INTEGER NOT NULL DEFAULT 0"
            )
            self._migrate_item_positions(connection)
        search_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(searches)")
        }
        if "suppress_relists" not in search_columns:
            connection.execute(
                "ALTER TABLE searches ADD COLUMN suppress_relists INTEGER NOT NULL DEFAULT 0"
            )
            self._migrate_global_suppress_relists(connection)
        search_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(searches)")
        }
        if "position" not in search_columns:
            connection.execute(
                "ALTER TABLE searches ADD COLUMN position INTEGER NOT NULL DEFAULT 0"
            )
            self._migrate_search_positions(connection)
        search_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(searches)")
        }
        if "incomplete_passes" not in search_columns:
            connection.execute(
                "ALTER TABLE searches ADD COLUMN incomplete_passes "
                "INTEGER NOT NULL DEFAULT 0"
            )

    def _migrate_item_positions(self, connection: sqlite3.Connection) -> None:
        """Numera los artículos 0..n-1 por tienda según el orden que se veía."""
        rows = connection.execute(
            "SELECT id, store_id FROM items "
            "ORDER BY store_id, COALESCE(alias, title) COLLATE NOCASE, id"
        ).fetchall()
        self._number_positions(connection, "items", "store_id", rows)

    def _migrate_search_positions(self, connection: sqlite3.Connection) -> None:
        """Numera las búsquedas 0..n-1 por tienda según el orden que se veía."""
        rows = connection.execute(
            "SELECT id, source_id FROM searches "
            "ORDER BY source_id, created_at DESC, id DESC"
        ).fetchall()
        self._number_positions(connection, "searches", "source_id", rows)

    def _number_positions(
        self,
        connection: sqlite3.Connection,
        table: str,
        group_column: str,
        rows: Sequence[sqlite3.Row],
    ) -> None:
        group = None
        position = 0
        for row in rows:
            if row[group_column] != group:
                group = row[group_column]
                position = 0
            connection.execute(
                f"UPDATE {table} SET position = ? WHERE id = ?", (position, row["id"])
            )
            position += 1

    def _migrate_global_suppress_relists(self, connection: sqlite3.Connection) -> None:
        """Pasa el antiguo ajuste global a cada búsqueda existente y lo borra."""
        row = connection.execute(
            "SELECT value FROM settings WHERE key = 'suppress_relists'"
        ).fetchone()
        if row is not None and row["value"] == "1":
            connection.execute("UPDATE searches SET suppress_relists = 1")
        connection.execute("DELETE FROM settings WHERE key = 'suppress_relists'")

    def _require_item(self, connection: sqlite3.Connection, item_id: int) -> None:
        row = connection.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            raise KeyError(f"Artículo {item_id} no existe")

    def _require_search(self, connection: sqlite3.Connection, search_id: int) -> None:
        row = connection.execute("SELECT 1 FROM searches WHERE id = ?", (search_id,)).fetchone()
        if row is None:
            raise KeyError(f"Búsqueda {search_id} no existe")

    # usuarios

    def count_users(self) -> int:
        with self._connect() as connection:
            return connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def create_user(self, username: str, password_hash: str, now: datetime) -> User:
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
                    (username, password_hash, _to_text(now)),
                )
                user_id = cursor.lastrowid
        except sqlite3.IntegrityError as exc:
            if "UNIQUE constraint failed" not in str(exc):
                raise
            raise DuplicateUser(f"Ya existe un usuario con el nombre «{username}»") from exc
        return User(
            id=user_id,
            username=username,
            password_hash=password_hash,
            created_at=now.astimezone(timezone.utc),
        )

    def create_first_user(
        self, username: str, password_hash: str, now: datetime
    ) -> User:
        """Crea el usuario solo si no hay ninguno; si ya hay, `DuplicateUser`."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                INSERT INTO users (username, password_hash, created_at)
                SELECT ?, ?, ?
                 WHERE NOT EXISTS (SELECT 1 FROM users)
                """,
                (username, password_hash, _to_text(now)),
            )
            if cursor.rowcount != 1:
                raise DuplicateUser(
                    "Ya existe un usuario; solo se crea el primero"
                )
            user_id = cursor.lastrowid
        return User(
            id=user_id,
            username=username,
            password_hash=password_hash,
            created_at=now.astimezone(timezone.utc),
        )

    def get_user(self, user_id: int) -> User | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return None if row is None else _user(row)

    def get_user_by_name(self, username: str) -> User | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM users WHERE username = ?", (username,)
            ).fetchone()
        return None if row is None else _user(row)

    def set_password_hash(self, user_id: int, password_hash: str) -> None:
        """Guarda la contraseña nueva y sube `session_epoch`: cierra todas sus sesiones."""
        with self._connect() as connection:
            connection.execute(
                "UPDATE users SET password_hash = ?, session_epoch = session_epoch + 1 "
                "WHERE id = ?",
                (password_hash, user_id),
            )

    def close_sessions(self, user_id: int) -> None:
        """Sube `session_epoch`: invalida las sesiones abiertas de ese usuario."""
        with self._connect() as connection:
            connection.execute(
                "UPDATE users SET session_epoch = session_epoch + 1 WHERE id = ?",
                (user_id,),
            )

    # artículos

    def add_item(
        self,
        store_id: str,
        url: str,
        title: str,
        image_url: str | None,
        next_check_at: datetime,
        now: datetime,
        alias: str | None = None,
    ) -> Item:
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO items (store_id, url, title, image_url, refresh_hours,
                                       alert_below_cents, alert_above_cents,
                                       alert_below_fired, alert_above_fired,
                                       last_price_cents, last_available, last_checked_at,
                                       last_error, next_check_at, created_at, alias, position)
                    VALUES (?, ?, ?, ?, NULL, NULL, NULL, 0, 0, NULL, NULL, NULL, NULL, ?, ?, ?,
                            COALESCE((SELECT MIN(position) - 1 FROM items WHERE store_id = ?), 0))
                    """,
                    (
                        store_id,
                        url,
                        title,
                        image_url,
                        _to_text(next_check_at),
                        _to_text(now),
                        alias,
                        store_id,
                    ),
                )
                item_id = cursor.lastrowid
        except sqlite3.IntegrityError as exc:
            if "UNIQUE constraint failed" not in str(exc):
                raise
            raise DuplicateItem(f"Ya existe un artículo con la URL {url}") from exc

        item = self.get_item(item_id)
        if item is None:
            raise KeyError(f"Artículo {item_id} no existe")
        return item

    def get_item(self, item_id: int) -> Item | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        return None if row is None else _item(row)

    def get_item_by_url(self, url: str) -> Item | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM items WHERE url = ?", (url,)).fetchone()
        return None if row is None else _item(row)

    def list_items(self) -> list[Item]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM items ORDER BY store_id, position, id"
            ).fetchall()
        return [_item(row) for row in rows]

    def reorder_items(self, store_id: str, ids: list[int]) -> None:
        """Guarda el orden de los artículos de una tienda; índice = posición."""
        self._reorder("items", "store_id", store_id, ids)

    def _reorder(
        self, table: str, group_column: str, key: str, ids: list[int]
    ) -> None:
        """Numera `ids` desde 0 en una transacción, validando el conjunto."""
        with self._connect() as connection:
            existing = [
                row["id"]
                for row in connection.execute(
                    f"SELECT id FROM {table} WHERE {group_column} = ?", (key,)
                )
            ]
            if len(ids) != len(set(ids)):
                raise ValueError("La lista de ids tiene repetidos.")
            if set(ids) != set(existing):
                raise ValueError(
                    "La lista de ids no es la de esa tienda: falta alguno, "
                    "sobra alguno o es de otra tienda."
                )
            for index, identifier in enumerate(ids):
                connection.execute(
                    f"UPDATE {table} SET position = ? WHERE id = ?",
                    (index, identifier),
                )

    def delete_item(self, item_id: int) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM items WHERE id = ?", (item_id,))

    def update_item_settings(
        self,
        item_id: int,
        refresh_hours: int | None,
        alert_below_cents: int | None,
        alert_above_cents: int | None,
        alert_any_change: bool,
        alias: str | None,
    ) -> Item:
        with self._connect() as connection:
            self._require_item(connection, item_id)
            row = connection.execute(
                "SELECT alert_below_cents, alert_above_cents FROM items WHERE id = ?",
                (item_id,),
            ).fetchone()
            assignments = [
                "refresh_hours = ?",
                "alert_below_cents = ?",
                "alert_above_cents = ?",
                "alert_any_change = ?",
                "alias = ?",
            ]
            params: list[object] = [
                refresh_hours,
                alert_below_cents,
                alert_above_cents,
                int(alert_any_change),
                alias,
            ]
            if row["alert_below_cents"] != alert_below_cents:
                assignments.append("alert_below_fired = 0")
            if row["alert_above_cents"] != alert_above_cents:
                assignments.append("alert_above_fired = 0")
            params.append(item_id)
            connection.execute(
                f"UPDATE items SET {', '.join(assignments)} WHERE id = ?", params
            )
        item = self.get_item(item_id)
        if item is None:
            raise KeyError(f"Artículo {item_id} no existe")
        return item

    def postpone_item(self, item_id: int, next_check_at: datetime) -> None:
        """Aplaza un artículo sin tocar su `last_error`."""
        with self._connect() as connection:
            self._require_item(connection, item_id)
            connection.execute(
                "UPDATE items SET next_check_at = ? WHERE id = ?",
                (_to_text(next_check_at), item_id),
            )

    def due_items(self, now: datetime) -> list[Item]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM items WHERE next_check_at <= ? ORDER BY next_check_at ASC",
                (_to_text(now),),
            ).fetchall()
        return [_item(row) for row in rows]

    def record_reading(
        self,
        item_id: int,
        taken_at: datetime,
        price_cents: int | None,
        available: bool,
        title: str | None,
        image_url: str | None,
        next_check_at: datetime,
    ) -> Reading:
        taken_text = _to_text(taken_at)
        with self._connect() as connection:
            self._require_item(connection, item_id)
            assignments = [
                "last_price_cents = ?",
                "last_available = ?",
                "last_checked_at = ?",
                "last_error = NULL",
                "next_check_at = ?",
            ]
            params: list[object] = [
                price_cents,
                int(available),
                taken_text,
                _to_text(next_check_at),
            ]
            if title is not None:
                assignments.append("title = ?")
                params.append(title)
            if image_url is not None:
                assignments.append("image_url = ?")
                params.append(image_url)
            params.append(item_id)
            connection.execute(
                f"UPDATE items SET {', '.join(assignments)} WHERE id = ?", params
            )
            cursor = connection.execute(
                "INSERT INTO readings (item_id, taken_at, price_cents, available) "
                "VALUES (?, ?, ?, ?)",
                (item_id, taken_text, price_cents, int(available)),
            )
            reading_id = cursor.lastrowid
        return Reading(
            id=reading_id,
            item_id=item_id,
            taken_at=taken_at.astimezone(timezone.utc),
            price_cents=price_cents,
            available=available,
        )

    def record_item_error(self, item_id: int, message: str, next_check_at: datetime) -> None:
        with self._connect() as connection:
            self._require_item(connection, item_id)
            connection.execute(
                "UPDATE items SET last_error = ?, next_check_at = ? WHERE id = ?",
                (message, _to_text(next_check_at), item_id),
            )

    def set_alert_fired(
        self, item_id: int, below: bool | None = None, above: bool | None = None
    ) -> None:
        with self._connect() as connection:
            self._require_item(connection, item_id)
            assignments: list[str] = []
            params: list[object] = []
            if below is not None:
                assignments.append("alert_below_fired = ?")
                params.append(int(below))
            if above is not None:
                assignments.append("alert_above_fired = ?")
                params.append(int(above))
            if assignments:
                params.append(item_id)
                connection.execute(
                    f"UPDATE items SET {', '.join(assignments)} WHERE id = ?", params
                )

    def set_item_auction(self, item_id: int, ends_at: datetime | None) -> None:
        """Guarda el fin de subasta; rearma el aviso si cambia más de 10 min."""
        with self._connect() as connection:
            self._require_item(connection, item_id)
            row = connection.execute(
                "SELECT auction_ends_at FROM items WHERE id = ?", (item_id,)
            ).fetchone()
            new_value = None if ends_at is None else _to_text(ends_at)
            old = _to_optional_datetime(row["auction_ends_at"])
            if old is None:
                rearm = ends_at is not None
            elif ends_at is None:
                rearm = True
            else:
                rearm = abs(ends_at - old) > AUCTION_REARM_MARGIN
            if rearm:
                connection.execute(
                    "UPDATE items SET auction_ends_at = ?, auction_alert_sent = 0 "
                    "WHERE id = ?",
                    (new_value, item_id),
                )
            else:
                connection.execute(
                    "UPDATE items SET auction_ends_at = ? WHERE id = ?",
                    (new_value, item_id),
                )

    def mark_auction_alert_sent(self, item_id: int) -> None:
        with self._connect() as connection:
            self._require_item(connection, item_id)
            connection.execute(
                "UPDATE items SET auction_alert_sent = 1 WHERE id = ?", (item_id,)
            )

    # lecturas

    def readings(self, item_id: int, limit: int | None = None) -> list[Reading]:
        with self._connect() as connection:
            if limit is None:
                rows = connection.execute(
                    "SELECT * FROM readings WHERE item_id = ? ORDER BY taken_at ASC, id ASC",
                    (item_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM readings WHERE item_id = ?
                         ORDER BY taken_at DESC, id DESC LIMIT ?
                    ) ORDER BY taken_at ASC, id ASC
                    """,
                    (item_id, limit),
                ).fetchall()
        return [_reading(row) for row in rows]

    def item_stats(self, item_id: int) -> ItemStats:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT COUNT(price_cents) AS count, MIN(price_cents) AS min_cents,
                       MAX(price_cents) AS max_cents, AVG(price_cents) AS avg_cents
                  FROM readings WHERE item_id = ?
                """,
                (item_id,),
            ).fetchone()
            first = connection.execute(
                "SELECT taken_at FROM readings WHERE item_id = ? "
                "ORDER BY taken_at ASC, id ASC LIMIT 1",
                (item_id,),
            ).fetchone()
        average = row["avg_cents"]
        return ItemStats(
            count=row["count"],
            min_cents=row["min_cents"],
            max_cents=row["max_cents"],
            avg_cents=None if average is None else int(average + 0.5),
            first_at=None if first is None else _to_datetime(first["taken_at"]),
        )

    # estado por tienda

    def get_store_state(self, store_key: str) -> StoreState:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM store_state WHERE store_id = ?", (store_key,)
            ).fetchone()
        if row is None:
            return StoreState(store_key, 0, None, None, None, None)
        return _store_state(row)

    def set_store_blocked(
        self,
        store_key: str,
        backoff_step: int,
        blocked_until: datetime,
        error: str,
        at: datetime,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO store_state
                    (store_id, backoff_step, blocked_until, last_error, last_block_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(store_id) DO UPDATE SET
                    backoff_step = excluded.backoff_step,
                    blocked_until = excluded.blocked_until,
                    last_error = excluded.last_error,
                    last_block_at = excluded.last_block_at
                """,
                (
                    store_key,
                    backoff_step,
                    _to_text(blocked_until),
                    error,
                    _to_text(at),
                ),
            )

    def set_store_ok(self, store_key: str, at: datetime) -> None:
        """Un acierto: levanta el bloqueo, pero no olvida la escalera ni la fecha de bloqueo."""
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO store_state
                    (store_id, blocked_until, last_ok_at, last_error)
                VALUES (?, NULL, ?, NULL)
                ON CONFLICT(store_id) DO UPDATE SET
                    blocked_until = NULL,
                    last_ok_at = excluded.last_ok_at,
                    last_error = NULL
                """,
                (store_key, _to_text(at)),
            )

    def set_store_error(self, store_key: str, error: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO store_state (store_id, last_error) VALUES (?, ?)
                ON CONFLICT(store_id) DO UPDATE SET last_error = excluded.last_error
                """,
                (store_key, error),
            )

    # registro de actividad

    def add_event(
        self,
        level: str,
        message: str,
        at: datetime,
        store_id: str | None = None,
        item_id: int | None = None,
    ) -> Event:
        if level not in EVENT_LEVELS:
            raise ValueError(
                f"Nivel de evento no válido: «{level}». Admitidos: {', '.join(EVENT_LEVELS)}"
            )
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO events (at, level, store_id, item_id, message) VALUES (?, ?, ?, ?, ?)",
                (_to_text(at), level, store_id, item_id, message),
            )
            event_id = cursor.lastrowid
        return Event(
            id=event_id,
            at=at.astimezone(timezone.utc),
            level=level,
            store_id=store_id,
            item_id=item_id,
            message=message,
        )

    def list_events(self, level: str | None = None, limit: int = 200) -> list[Event]:
        with self._connect() as connection:
            if level is None:
                rows = connection.execute(
                    "SELECT * FROM events ORDER BY at DESC, id DESC LIMIT ?", (limit,)
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM events WHERE level = ? ORDER BY at DESC, id DESC LIMIT ?",
                    (level, limit),
                ).fetchall()
        return [_event(row) for row in rows]

    def count_events(self) -> dict[str, int]:
        """Cuenta los eventos por nivel; los niveles sin eventos valen 0."""
        counts = dict.fromkeys(EVENT_LEVELS, 0)
        with self._connect() as connection:
            for row in connection.execute("SELECT level, COUNT(*) AS n FROM events GROUP BY level"):
                counts[row["level"]] = row["n"]
        return counts

    # registro de peticiones

    def record_request(self, log: RequestLog) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO requests (at, store_id, route, url, outcome, status,
                                      elapsed_ms, session_age_seconds, cookie_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _to_text(log.at),
                    log.store_id,
                    log.route,
                    log.url,
                    log.outcome,
                    log.status,
                    log.elapsed_ms,
                    log.session_age_seconds,
                    log.cookie_count,
                ),
            )

    def list_requests(self, since: datetime) -> list[RequestLog]:
        """Las peticiones registradas desde `since`, de la más antigua a la más nueva."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM requests WHERE at >= ? ORDER BY at ASC, id ASC",
                (_to_text(since),),
            ).fetchall()
        return [_request_log(row) for row in rows]

    # búsquedas

    def add_search(
        self,
        source_id: str,
        query_text: str,
        *,
        min_price_cents: int | None,
        max_price_cents: int | None,
        category: str | None,
        excluded_words: str,
        refresh_hours: int | None,
        next_check_at: datetime,
        now: datetime,
        suppress_relists: bool = False,
    ) -> Search:
        category = category if category else None
        with self._connect() as connection:
            duplicate = connection.execute(
                """
                SELECT 1 FROM searches
                 WHERE source_id = ? AND query_text = ?
                   AND min_price_cents IS ? AND max_price_cents IS ? AND category IS ?
                """,
                (source_id, query_text, min_price_cents, max_price_cents, category),
            ).fetchone()
            if duplicate is not None:
                raise ValueError("Esa búsqueda ya existe")
            cursor = connection.execute(
                """
                INSERT INTO searches (source_id, query_text, min_price_cents, max_price_cents,
                                      category, excluded_words, refresh_hours, active,
                                      had_results, empty_streak, empty_alert_sent,
                                      next_check_at, created_at, suppress_relists, position)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, 0, 0, ?, ?, ?,
                        COALESCE((SELECT MIN(position) - 1 FROM searches WHERE source_id = ?), 0))
                """,
                (
                    source_id,
                    query_text,
                    min_price_cents,
                    max_price_cents,
                    category,
                    excluded_words,
                    refresh_hours,
                    _to_text(next_check_at),
                    _to_text(now),
                    int(suppress_relists),
                    source_id,
                ),
            )
            search_id = cursor.lastrowid
        search = self.get_search(search_id)
        if search is None:
            raise KeyError(f"Búsqueda {search_id} no existe")
        return search

    def get_search(self, search_id: int) -> Search | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM searches WHERE id = ?", (search_id,)
            ).fetchone()
        return None if row is None else _search(row)

    def list_searches(self) -> list[Search]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM searches ORDER BY position, id"
            ).fetchall()
        return [_search(row) for row in rows]

    def reorder_searches(self, source_id: str, ids: list[int]) -> None:
        """Guarda el orden de las búsquedas de una tienda; índice = posición."""
        self._reorder("searches", "source_id", source_id, ids)

    def update_search(
        self,
        search_id: int,
        *,
        query_text: str,
        min_price_cents: int | None,
        max_price_cents: int | None,
        category: str | None,
        excluded_words: str,
        refresh_hours: int | None,
        now: datetime,
        suppress_relists: bool = False,
    ) -> int:
        if not query_text.strip():
            raise ValueError("Escribe qué quieres buscar.")
        category = category if category else None
        with self._connect() as connection:
            self._require_search(connection, search_id)
            current = connection.execute(
                "SELECT source_id, query_text, min_price_cents, max_price_cents, "
                "category, excluded_words FROM searches WHERE id = ?",
                (search_id,),
            ).fetchone()
            duplicate = connection.execute(
                """
                SELECT 1 FROM searches
                 WHERE source_id = ? AND query_text = ?
                   AND min_price_cents IS ? AND max_price_cents IS ? AND category IS ?
                   AND id != ?
                """,
                (
                    current["source_id"],
                    query_text,
                    min_price_cents,
                    max_price_cents,
                    category,
                    search_id,
                ),
            ).fetchone()
            if duplicate is not None:
                raise ValueError("Esa búsqueda ya existe")
            assignments = [
                "query_text = ?",
                "min_price_cents = ?",
                "max_price_cents = ?",
                "category = ?",
                "excluded_words = ?",
                "refresh_hours = ?",
                "suppress_relists = ?",
            ]
            values: list[object] = [
                query_text,
                min_price_cents,
                max_price_cents,
                category,
                excluded_words,
                refresh_hours,
                int(suppress_relists),
            ]
            if (
                query_text != current["query_text"]
                or category != current["category"]
                or widens_price_range(
                    current["min_price_cents"],
                    current["max_price_cents"],
                    min_price_cents,
                    max_price_cents,
                )
            ):
                assignments.extend(
                    [
                        "baseline_at = NULL",
                        "baseline_max_numeric_id = NULL",
                        "incomplete_passes = 0",
                        "had_results = 0",
                        "empty_streak = 0",
                        "empty_alert_sent = 0",
                        "last_error = NULL",
                        "next_check_at = ?",
                    ]
                )
                values.append(_to_text(now))
            values.append(search_id)
            connection.execute(
                f"UPDATE searches SET {', '.join(assignments)} WHERE id = ?", values
            )
            hidden = self._apply_excluded_words(
                connection,
                search_id,
                source_id=current["source_id"],
                previous_words=parse_excluded_words(current["excluded_words"]),
                current_words=parse_excluded_words(excluded_words),
                query=SearchQuery(
                    text=query_text,
                    min_price_cents=min_price_cents,
                    max_price_cents=max_price_cents,
                    category=category,
                ),
                now=now,
            )
        return hidden

    def _apply_excluded_words(
        self,
        connection: sqlite3.Connection,
        search_id: int,
        *,
        source_id: str,
        previous_words: Sequence[str],
        current_words: Sequence[str],
        query: SearchQuery,
        now: datetime,
    ) -> int:
        """Marca como ocultos los que casan con las palabras nuevas y devuelve los que ya no casan."""
        rows = connection.execute(
            "SELECT id, title, price_cents, seller, filtered FROM search_results "
            "WHERE search_id = ?",
            (search_id,),
        ).fetchall()
        blocked = {
            row["seller"]
            for row in connection.execute(
                "SELECT seller FROM blocked_sellers WHERE source_id = ? "
                "AND (search_id IS NULL OR search_id = ?)",
                (source_id, search_id),
            )
        }
        hide_ids: list[int] = []
        restore_ids: list[int] = []
        for row in rows:
            if not row["filtered"]:
                if title_has_excluded(row["title"], current_words):
                    hide_ids.append(row["id"])
                continue
            if not title_has_excluded(row["title"], previous_words):
                continue
            if title_has_excluded(row["title"], current_words):
                continue
            if not price_in_range(row["price_cents"], query):
                continue
            if row["seller"] is not None and row["seller"] in blocked:
                continue
            restore_ids.append(row["id"])
        if hide_ids:
            placeholders = ", ".join("?" for _ in hide_ids)
            connection.execute(
                f"UPDATE search_results SET filtered = 1 WHERE id IN ({placeholders})",
                hide_ids,
            )
        if restore_ids:
            placeholders = ", ".join("?" for _ in restore_ids)
            connection.execute(
                "UPDATE search_results SET filtered = 0, "
                f"notified_at = COALESCE(notified_at, ?) WHERE id IN ({placeholders})",
                [_to_text(now), *restore_ids],
            )
        return len(hide_ids)

    def set_search_active(self, search_id: int, active: bool) -> None:
        with self._connect() as connection:
            self._require_search(connection, search_id)
            connection.execute(
                "UPDATE searches SET active = ? WHERE id = ?", (int(active), search_id)
            )

    def set_search_suppress_relists(self, search_id: int, suppress: bool) -> None:
        with self._connect() as connection:
            self._require_search(connection, search_id)
            connection.execute(
                "UPDATE searches SET suppress_relists = ? WHERE id = ?",
                (int(suppress), search_id),
            )

    def set_search_refresh_hours(self, search_id: int, refresh_hours: int | None) -> None:
        with self._connect() as connection:
            self._require_search(connection, search_id)
            connection.execute(
                "UPDATE searches SET refresh_hours = ? WHERE id = ?",
                (refresh_hours, search_id),
            )

    def set_source_suppress_relists(self, source_id: str, suppress: bool) -> int:
        """Aplica «omitir repetidos» a todas las búsquedas de la tienda; devuelve cuántas."""
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE searches SET suppress_relists = ? WHERE source_id = ?",
                (int(suppress), source_id),
            )
        return cursor.rowcount

    def delete_search(self, search_id: int) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM searches WHERE id = ?", (search_id,))

    def due_searches(self, now: datetime) -> list[Search]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM searches WHERE active = 1 AND next_check_at <= ? "
                "ORDER BY next_check_at ASC, id ASC",
                (_to_text(now),),
            ).fetchall()
        return [_search(row) for row in rows]

    def record_search_pass(
        self,
        search_id: int,
        *,
        checked_at: datetime,
        next_check_at: datetime,
        had_results: bool | None,
        empty_streak: int,
        empty_alert_sent: bool,
        baseline_at: datetime | None,
        baseline_max_numeric_id: int | None,
        incomplete_passes: int = 0,
    ) -> None:
        with self._connect() as connection:
            self._require_search(connection, search_id)
            assignments = [
                "last_error = NULL",
                "last_checked_at = ?",
                "next_check_at = ?",
                "empty_streak = ?",
                "empty_alert_sent = ?",
                "incomplete_passes = ?",
            ]
            params: list[object] = [
                _to_text(checked_at),
                _to_text(next_check_at),
                empty_streak,
                int(empty_alert_sent),
                incomplete_passes,
            ]
            if had_results is not None:
                assignments.append("had_results = had_results OR ?")
                params.append(int(had_results))
            if baseline_at is not None:
                assignments.append("baseline_at = ?")
                params.append(_to_text(baseline_at))
            if baseline_max_numeric_id is not None:
                assignments.append("baseline_max_numeric_id = ?")
                params.append(baseline_max_numeric_id)
            params.append(search_id)
            connection.execute(
                f"UPDATE searches SET {', '.join(assignments)} WHERE id = ?", params
            )

    def record_search_error(
        self, search_id: int, message: str, next_check_at: datetime
    ) -> None:
        with self._connect() as connection:
            self._require_search(connection, search_id)
            connection.execute(
                "UPDATE searches SET last_error = ?, next_check_at = ? WHERE id = ?",
                (message, _to_text(next_check_at), search_id),
            )

    def postpone_search(self, search_id: int, next_check_at: datetime) -> None:
        with self._connect() as connection:
            self._require_search(connection, search_id)
            connection.execute(
                "UPDATE searches SET next_check_at = ? WHERE id = ?",
                (_to_text(next_check_at), search_id),
            )

    def seen_listing_ids(self, search_id: int) -> set[str]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT listing_id FROM search_results WHERE search_id = ?", (search_id,)
            ).fetchall()
        return {row["listing_id"] for row in rows}

    def add_search_result(
        self,
        search_id: int,
        listing: Listing,
        *,
        first_seen_at: datetime,
        in_baseline: bool,
        relist_of: int | None,
        reappeared: bool,
        filtered: bool,
    ) -> SearchResult:
        with self._connect() as connection:
            self._require_search(connection, search_id)
            duplicate = connection.execute(
                "SELECT 1 FROM search_results WHERE search_id = ? AND listing_id = ?",
                (search_id, listing.listing_id),
            ).fetchone()
            if duplicate is not None:
                raise ValueError(
                    f"Ese resultado ya está en la búsqueda {search_id}: {listing.listing_id}"
                )
            cursor = connection.execute(
                """
                INSERT INTO search_results (search_id, listing_id, title, url, price_cents,
                                            image_url, seller, is_auction, auction_ends_at,
                                            listed_at, numeric_id, first_seen_at, in_baseline,
                                            relist_of, reappeared, filtered, notified_at, seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                """,
                (
                    search_id,
                    listing.listing_id,
                    listing.title,
                    listing.url,
                    listing.price_cents,
                    listing.image_url,
                    listing.seller,
                    int(listing.is_auction),
                    None if listing.auction_ends_at is None else _to_text(listing.auction_ends_at),
                    None if listing.listed_at is None else _to_text(listing.listed_at),
                    listing.numeric_id,
                    _to_text(first_seen_at),
                    int(in_baseline),
                    relist_of,
                    int(reappeared),
                    int(filtered),
                ),
            )
            result_id = cursor.lastrowid
        result = self.get_search_result(result_id)
        if result is None:
            raise KeyError(f"Resultado {result_id} no existe")
        return result

    def find_relist_candidate(
        self,
        search_id: int,
        *,
        normalized_title: str,
        price_cents: int | None,
        seller: str | None,
        since: datetime,
        before: datetime | None = None,
    ) -> SearchResult | None:
        query = (
            "SELECT * FROM search_results WHERE search_id = ? AND first_seen_at >= ? "
            "AND price_cents IS ?"
        )
        params: list[object] = [search_id, _to_text(since), price_cents]
        if before is not None:
            query += " AND first_seen_at < ?"
            params.append(_to_text(before))
        query += " ORDER BY first_seen_at DESC, id DESC"
        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
        for row in rows:
            candidate_seller = row["seller"]
            if seller is not None and candidate_seller is not None and seller != candidate_seller:
                continue
            if normalize_title(row["title"]) == normalized_title:
                return _search_result(row)
        return None

    def pending_notifications(self) -> list[SearchResult]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM search_results WHERE notified_at IS NULL "
                "AND in_baseline = 0 AND filtered = 0 "
                "ORDER BY search_id ASC, first_seen_at ASC, id ASC"
            ).fetchall()
        return [_search_result(row) for row in rows]

    def mark_notified(self, result_ids: Sequence[int], at: datetime) -> None:
        ids = list(result_ids)
        if not ids:
            return
        placeholders = ", ".join("?" for _ in ids)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE search_results SET notified_at = ? WHERE id IN ({placeholders})",
                [_to_text(at), *ids],
            )

    def list_search_results(self, search_id: int, *, limit: int = 200) -> list[SearchResult]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM search_results WHERE search_id = ? AND filtered = 0 "
                "ORDER BY first_seen_at DESC, id DESC LIMIT ?",
                (search_id, limit),
            ).fetchall()
        return [_search_result(row) for row in rows]

    def list_recent_results(
        self, source_id: str | None = None, *, limit: int
    ) -> list[SearchResult]:
        """Anuncios contables de todas las búsquedas (o de una tienda), recientes primero."""
        query = (
            "SELECT r.* FROM search_results r JOIN searches s ON s.id = r.search_id "
            "WHERE r.in_baseline = 0 AND r.filtered = 0"
        )
        params: list[object] = []
        if source_id is not None:
            query += " AND s.source_id = ?"
            params.append(source_id)
        query += " ORDER BY r.first_seen_at DESC, r.id DESC LIMIT ?"
        params.append(limit)
        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return [_search_result(row) for row in rows]

    def count_unseen_by_search(self) -> dict[int, int]:
        """Resultados contables sin ver por búsqueda; las búsquedas sin ninguno no aparecen."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT search_id, COUNT(*) AS n FROM search_results "
                "WHERE seen_at IS NULL AND in_baseline = 0 AND filtered = 0 "
                "GROUP BY search_id"
            ).fetchall()
        return {row["search_id"]: row["n"] for row in rows}

    def mark_result_seen(self, result_id: int, at: datetime) -> None:
        """Marca un resultado como visto si aún no lo estaba; si no existe, no hace nada."""
        with self._connect() as connection:
            connection.execute(
                "UPDATE search_results SET seen_at = ? WHERE id = ? AND seen_at IS NULL",
                (_to_text(at), result_id),
            )

    def mark_results_seen(self, result_ids: Sequence[int], at: datetime) -> None:
        """Marca como vistos los resultados dados que aún no lo estaban, en una transacción."""
        ids = list(result_ids)
        if not ids:
            return
        placeholders = ", ".join("?" for _ in ids)
        with self._connect() as connection:
            connection.execute(
                "UPDATE search_results SET seen_at = ? "
                f"WHERE seen_at IS NULL AND id IN ({placeholders})",
                [_to_text(at), *ids],
            )

    def mark_seen_up_to(
        self,
        max_id: int,
        at: datetime,
        *,
        search_id: int | None = None,
        source_id: str | None = None,
    ) -> None:
        """Marca como vistos todos los resultados sin ver con id <= max_id, con sus filtros."""
        query = "UPDATE search_results SET seen_at = ? WHERE seen_at IS NULL AND id <= ?"
        params: list[object] = [_to_text(at), max_id]
        if search_id is not None:
            query += " AND search_id = ?"
            params.append(search_id)
        if source_id is not None:
            query += " AND search_id IN (SELECT id FROM searches WHERE source_id = ?)"
            params.append(source_id)
        with self._connect() as connection:
            connection.execute(query, params)

    def weekly_new_counts(
        self, search_id: int, *, weeks: int, now: datetime
    ) -> list[tuple[date, int]]:
        now_date = now.astimezone(timezone.utc).date()
        current_week = now_date - timedelta(days=now_date.weekday())
        starts = [
            current_week - timedelta(weeks=offset) for offset in range(weeks - 1, -1, -1)
        ]
        counts = dict.fromkeys(starts, 0)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT first_seen_at FROM search_results WHERE search_id = ? "
                "AND in_baseline = 0 AND filtered = 0",
                (search_id,),
            ).fetchall()
        for row in rows:
            seen_date = _to_datetime(row["first_seen_at"]).astimezone(timezone.utc).date()
            week_start = seen_date - timedelta(days=seen_date.weekday())
            if week_start in counts:
                counts[week_start] += 1
        return [(start, counts[start]) for start in starts]

    def get_search_result(self, result_id: int) -> SearchResult | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM search_results WHERE id = ?", (result_id,)
            ).fetchone()
        return None if row is None else _search_result(row)

    def get_search_results(self, result_ids: Sequence[int]) -> list[SearchResult]:
        """Anuncios con esos ids, en el orden pedido; los que ya no existen se omiten."""
        ids = list(result_ids)
        if not ids:
            return []
        placeholders = ", ".join("?" for _ in ids)
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM search_results WHERE id IN ({placeholders})", ids
            ).fetchall()
        by_id = {row["id"]: _search_result(row) for row in rows}
        found: list[SearchResult] = []
        seen: set[int] = set()
        for result_id in ids:
            if result_id in seen or result_id not in by_id:
                continue
            seen.add(result_id)
            found.append(by_id[result_id])
        return found

    def add_blocked_seller(
        self, source_id: str, seller: str, search_id: int | None, now: datetime
    ) -> BlockedSeller:
        with self._connect() as connection:
            duplicate = connection.execute(
                "SELECT 1 FROM blocked_sellers "
                "WHERE source_id = ? AND seller = ? AND search_id IS ?",
                (source_id, seller, search_id),
            ).fetchone()
            if duplicate is not None:
                raise ValueError(f"El vendedor «{seller}» ya está bloqueado")
            cursor = connection.execute(
                "INSERT INTO blocked_sellers (source_id, seller, search_id, created_at) "
                "VALUES (?, ?, ?, ?)",
                (source_id, seller, search_id, _to_text(now)),
            )
            blocked_id = cursor.lastrowid
        return BlockedSeller(
            id=blocked_id,
            source_id=source_id,
            seller=seller,
            search_id=search_id,
            created_at=now.astimezone(timezone.utc),
        )

    def remove_blocked_seller(self, blocked_id: int) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM blocked_sellers WHERE id = ?", (blocked_id,))

    def list_blocked_sellers(self, source_id: str | None = None) -> list[BlockedSeller]:
        with self._connect() as connection:
            if source_id is None:
                rows = connection.execute(
                    "SELECT * FROM blocked_sellers ORDER BY id ASC"
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM blocked_sellers WHERE source_id = ? ORDER BY id ASC",
                    (source_id,),
                ).fetchall()
        return [_blocked_seller(row) for row in rows]

    def is_seller_blocked(self, source_id: str, seller: str, search_id: int | None) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM blocked_sellers WHERE source_id = ? AND seller = ? "
                "AND (search_id IS NULL OR search_id IS ?)",
                (source_id, seller, search_id),
            ).fetchone()
        return row is not None

    def delete_seller_data(self, source_id: str, names: Iterable[str]) -> int:
        """Borra resultados y bloqueos de esos vendedores en esa tienda; devuelve filas."""
        names = list(names)
        if not names:
            return 0
        placeholders = ", ".join("?" for _ in names)
        with self._connect() as connection:
            connection.execute("PRAGMA secure_delete = ON")
            results = connection.execute(
                f"DELETE FROM search_results WHERE seller COLLATE NOCASE IN ({placeholders}) "
                "AND search_id IN (SELECT id FROM searches WHERE source_id = ?)",
                (*names, source_id),
            ).rowcount
            blocked = connection.execute(
                f"DELETE FROM blocked_sellers WHERE source_id = ? "
                f"AND seller COLLATE NOCASE IN ({placeholders})",
                (source_id, *names),
            ).rowcount
        return results + blocked

    # ajustes clave-valor

    def mail_migration_pending(self) -> bool:
        """Queda por pasar a las notificaciones una cuenta de correo de antes de la 1.0."""
        return bool(
            self.get_setting(SETTING_SMTP_USER) and self.get_setting(SETTING_SMTP_APP_PASSWORD)
        )

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._connect() as connection:
            row = connection.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return default if row is None else row["value"]

    def set_setting(self, key: str, value: str | None) -> None:
        with self._connect() as connection:
            if value is None:
                connection.execute("DELETE FROM settings WHERE key = ?", (key,))
            else:
                connection.execute(
                    """
                    INSERT INTO settings (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, value),
                )

    def delete_settings(self, keys: Sequence[str]) -> None:
        """Borra varias claves de `settings` a la vez."""
        names = list(keys)
        if not names:
            return
        placeholders = ", ".join("?" for _ in names)
        with self._connect() as connection:
            connection.execute(
                f"DELETE FROM settings WHERE key IN ({placeholders})", names
            )
