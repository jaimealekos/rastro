"""Carga de la configuración TOML y gestión de la clave secreta de sesión."""

import logging
import os
import re
import secrets
import tempfile
import tomllib
from dataclasses import MISSING, dataclass, field, fields
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rastro._vendor.webstalker.quiet_hours import QuietHours


@dataclass(frozen=True)
class Config:
    """Configuración de Rastro con valores por defecto validados."""

    data_dir: Path = Path("data")          # relativo al directorio de trabajo si no es absoluto
    host: str = "0.0.0.0"
    port: int = 8079
    mode: str = "live"                     # "live" | "mock"
    default_refresh_hours: int = 24        # valor inicial del ajuste; luego manda el ajuste de la base
    min_refresh_hours: int = 1
    max_refresh_hours: int = 720
    default_search_refresh_hours: int = 24  # valor por defecto de una búsqueda sin refresco propio
    min_search_refresh_hours: int = 1
    search_max_pages: int = 3              # páginas que se leen como mucho por búsqueda y pasada
    search_empty_alert_after: int = 3      # pasadas seguidas sin resultados antes de avisar
    relist_window_days: int = 30           # ventana para detectar un anuncio resubido
    search_digest_hour: str = "09:00"      # valor de partida de la migración a notificaciones (hora HH:MM)
    auction_alert_lead_minutes: int = 180  # antelación del aviso de fin de subasta
    refresh_jitter_ratio: float = 0.1      # hacia abajo: el intervalo real nunca supera el configurado
    request_gap_seconds: float = 120.0     # hueco mínimo entre dos peticiones a la misma tienda
    request_jitter_seconds: float = 600.0  # azar añadido al hueco: uniforme en [0, este valor]
    request_timeout_seconds: float = 30.0
    backoff_minutes: tuple[int, ...] = (240, 480, 720)
    backoff_jitter_ratio: float = 0.2      # azar al alza sobre cada escalón de retroceso
    backoff_memory_hours: int = 12         # memoria de la escalera; 0 = sin memoria
    network_retry_minutes: int = 60        # espera tras un error de red antes de reintentar
    block_cooldown_minutes: int = 180      # pausa cruzada de la tienda tras un bloqueo
    block_cooldown_jitter_minutes: int = 60  # azar añadido a esa pausa cruzada
    recovery_rest_minutes: int = 60        # descanso de una ruta que vuelve a responder tras un bloqueo
    recovery_rest_jitter_minutes: int = 30  # azar añadido a ese descanso
    quiet_hours: str = "00:00-08:00"       # franja de silencio en hora local; "" la desactiva
    quiet_advance_minutes: int = 120       # adelanto máximo de una lectura que caiga en la franja
    quiet_wake_spread_minutes: int = 90    # escalonado de cada tienda al salir del silencio
    proxies: dict[str, str] = field(default_factory=dict)  # nombre de ruta -> URL del proxy
    loop_interval_seconds: int = 60
    session_days: int = 30
    smtp_host: str = "smtp.gmail.com"      # valor de partida de la migración a notificaciones
    smtp_port: int = 465                   # valor de partida de la migración a notificaciones
    timezone: str = "Europe/Madrid"
    log_level: str = "INFO"
    wallapop_latitude: float = 40.4168     # ubicación de las búsquedas de Wallapop (Madrid)
    wallapop_longitude: float = -3.7038
    ebay_deletion_endpoint: str = ""       # URL pública de avisos de eBay; vacía = apagado
    tunnel_socks_port: int = 18080         # puerto local del SOCKS5 del túnel SSH

    @property
    def db_path(self) -> Path:
        """Ruta de la base de datos dentro de `data_dir`."""
        return self.data_dir / "rastro.db"


class ConfigError(Exception):
    """Configuración inválida: fichero ausente, TOML ilegible o valor no admitido."""


_FIELD_NAMES: tuple[str, ...] = tuple(item.name for item in fields(Config))
MAX_PORT = 65535
MAX_JITTER_RATIO = 0.5
MIN_LOOP_INTERVAL_SECONDS = 5
SECRET_BYTES = 32
_log = logging.getLogger(__name__)

SECRET_FILENAME = "secret.key"
PROXY_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
PROXY_SCHEMES = ("socks5", "socks5h", "http", "https")
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_STR_FIELDS = (
    "host",
    "mode",
    "smtp_host",
    "timezone",
    "log_level",
    "quiet_hours",
    "search_digest_hour",
    "ebay_deletion_endpoint",
)
_INT_FIELDS = (
    "port",
    "default_refresh_hours",
    "min_refresh_hours",
    "max_refresh_hours",
    "default_search_refresh_hours",
    "min_search_refresh_hours",
    "search_max_pages",
    "search_empty_alert_after",
    "relist_window_days",
    "auction_alert_lead_minutes",
    "quiet_advance_minutes",
    "backoff_memory_hours",
    "network_retry_minutes",
    "block_cooldown_minutes",
    "block_cooldown_jitter_minutes",
    "recovery_rest_minutes",
    "recovery_rest_jitter_minutes",
    "quiet_wake_spread_minutes",
    "loop_interval_seconds",
    "session_days",
    "smtp_port",
    "tunnel_socks_port",
)
_NUMBER_FIELDS = (
    "refresh_jitter_ratio",
    "request_gap_seconds",
    "request_jitter_seconds",
    "request_timeout_seconds",
    "backoff_jitter_ratio",
    "wallapop_latitude",
    "wallapop_longitude",
)


def _defaults() -> dict[str, object]:
    defaults: dict[str, object] = {}
    for item in fields(Config):
        if item.default is not MISSING:
            defaults[item.name] = item.default
        else:
            defaults[item.name] = item.default_factory()
    return defaults


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _invalid(path: Path, key: str, value: object, expected: str) -> ConfigError:
    return ConfigError(
        f"Valor no válido en {path} para «{key}»: {value!r}. Se esperaba {expected}."
    )


def load_config(path: Path | None = None) -> Config:
    """Carga la configuración desde `path`, `RASTRO_CONFIG` o los valores por defecto."""
    if path is None:
        env_path = os.environ.get("RASTRO_CONFIG")
        if env_path is None:
            return Config()
        path = Path(env_path)

    if not path.exists():
        raise ConfigError(
            f"No existe el fichero de configuración {path}. Quita --config / "
            "RASTRO_CONFIG o crea el fichero a partir de config.example.toml"
        )

    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"No se pudo leer el TOML {path}: {exc}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(
            f"No se pudo leer el fichero de configuración {path}: {exc}"
        ) from exc

    return _build_config(data, path)


def _build_config(data: dict[str, object], path: Path) -> Config:
    unknown = [key for key in data if key not in _FIELD_NAMES]
    if unknown:
        valid = ", ".join(_FIELD_NAMES)
        raise ConfigError(
            f"Clave desconocida en {path}: {unknown[0]}. Claves válidas: {valid}"
        )

    values = _defaults()
    values.update(data)

    if "data_dir" in data:
        raw = data["data_dir"]
        if not isinstance(raw, str):
            raise _invalid(path, "data_dir", raw, "una cadena de texto")
        values["data_dir"] = Path(raw)

    if "backoff_minutes" in data:
        raw = data["backoff_minutes"]
        if not isinstance(raw, list) or not all(_is_int(item) for item in raw):
            raise _invalid(path, "backoff_minutes", raw, "una lista de enteros")
        values["backoff_minutes"] = tuple(raw)

    _validate(path, values)
    return Config(**values)


def _validate(path: Path, values: dict[str, object]) -> None:
    _validate_types(path, values)
    for key, predicate, expected in _RANGE_RULES:
        if not predicate(values):
            raise _invalid(path, key, values[key], expected)
    _validate_quiet_hours(path, values["quiet_hours"])
    _validate_search_digest_hour(path, values["search_digest_hour"])
    _validate_proxies(path, values["proxies"])
    _validate_ebay_deletion_endpoint(path, values["ebay_deletion_endpoint"])


def _validate_types(path: Path, values: dict[str, object]) -> None:
    for key in _STR_FIELDS:
        if not isinstance(values[key], str):
            raise _invalid(path, key, values[key], "una cadena de texto")
    for key in _INT_FIELDS:
        if not _is_int(values[key]):
            raise _invalid(path, key, values[key], "un número entero")
    for key in _NUMBER_FIELDS:
        if not _is_number(values[key]):
            raise _invalid(path, key, values[key], "un número")
    if not isinstance(values["proxies"], dict):
        raise _invalid(path, "proxies", values["proxies"], "una tabla [proxies]")


def _validate_quiet_hours(path: Path, raw: object) -> None:
    try:
        QuietHours.parse(raw)  # type: ignore[arg-type]
    except ValueError as exc:
        raise ConfigError(
            f"Valor no válido en {path} para «quiet_hours»: {raw!r}. {exc}"
        ) from exc


def _validate_search_digest_hour(path: Path, raw: object) -> None:
    if not isinstance(raw, str) or not HHMM_RE.match(raw):
        raise _invalid(path, "search_digest_hour", raw, "una hora HH:MM entre 00:00 y 23:59")


def _validate_ebay_deletion_endpoint(path: Path, raw: object) -> None:
    if not isinstance(raw, str) or raw == "":
        return
    expected = "una URL https con host"
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise _invalid(path, "ebay_deletion_endpoint", raw, expected) from exc
    if parts.scheme != "https" or not parts.hostname:
        raise _invalid(path, "ebay_deletion_endpoint", raw, expected)


def _validate_proxies(path: Path, proxies: object) -> None:
    for name, url in proxies.items():  # type: ignore[union-attr]
        if name == "directa" or not PROXY_NAME_RE.match(name):
            raise _invalid(
                path,
                f"proxies.{name}",
                name,
                "un nombre en minúsculas (letras, dígitos, «-» o «_») distinto de directa",
            )
        if not isinstance(url, str) or urlsplit(url).scheme not in PROXY_SCHEMES:
            raise _invalid(
                path,
                f"proxies.{name}",
                url,
                "una URL con esquema socks5, socks5h, http o https",
            )


def _timezone_is_valid(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


_RANGE_RULES = (
    ("mode", lambda v: v["mode"] in ("live", "mock"), 'uno de "live" o "mock"'),
    (
        "port",
        lambda v: 1 <= v["port"] <= MAX_PORT,
        f"un entero entre 1 y {MAX_PORT}",
    ),
    (
        "tunnel_socks_port",
        lambda v: 1 <= v["tunnel_socks_port"] <= MAX_PORT,
        f"un entero entre 1 y {MAX_PORT}",
    ),
    (
        "min_refresh_hours",
        lambda v: v["min_refresh_hours"] >= 1,
        "un entero mayor o igual que 1",
    ),
    (
        "max_refresh_hours",
        lambda v: v["max_refresh_hours"] >= v["min_refresh_hours"],
        "un entero mayor o igual que min_refresh_hours",
    ),
    (
        "default_search_refresh_hours",
        lambda v: v["default_search_refresh_hours"] >= 1,
        "un entero mayor o igual que 1",
    ),
    (
        "min_search_refresh_hours",
        lambda v: v["min_search_refresh_hours"] >= 1,
        "un entero mayor o igual que 1",
    ),
    (
        "search_max_pages",
        lambda v: v["search_max_pages"] >= 1,
        "un entero mayor o igual que 1",
    ),
    (
        "search_empty_alert_after",
        lambda v: v["search_empty_alert_after"] >= 1,
        "un entero mayor o igual que 1",
    ),
    (
        "relist_window_days",
        lambda v: v["relist_window_days"] >= 1,
        "un entero mayor o igual que 1",
    ),
    (
        "auction_alert_lead_minutes",
        lambda v: v["auction_alert_lead_minutes"] >= 1,
        "un entero mayor o igual que 1",
    ),
    (
        "default_refresh_hours",
        lambda v: v["min_refresh_hours"] <= v["default_refresh_hours"] <= v["max_refresh_hours"],
        "un entero entre min_refresh_hours y max_refresh_hours",
    ),
    (
        "refresh_jitter_ratio",
        lambda v: 0 <= v["refresh_jitter_ratio"] <= MAX_JITTER_RATIO,
        f"un número entre 0 y {MAX_JITTER_RATIO}",
    ),
    (
        "request_gap_seconds",
        lambda v: v["request_gap_seconds"] >= 0,
        "un número mayor o igual que 0",
    ),
    (
        "request_jitter_seconds",
        lambda v: v["request_jitter_seconds"] >= 0,
        "un número mayor o igual que 0",
    ),
    (
        "request_timeout_seconds",
        lambda v: v["request_timeout_seconds"] > 0,
        "un número mayor que 0",
    ),
    (
        "backoff_minutes",
        lambda v: bool(v["backoff_minutes"])
        and all(item > 0 for item in v["backoff_minutes"]),
        "una lista no vacía de enteros mayores que 0",
    ),
    (
        "backoff_jitter_ratio",
        lambda v: 0 <= v["backoff_jitter_ratio"] <= MAX_JITTER_RATIO,
        f"un número entre 0 y {MAX_JITTER_RATIO}",
    ),
    (
        "backoff_memory_hours",
        lambda v: v["backoff_memory_hours"] >= 0,
        "un entero mayor o igual que 0",
    ),
    (
        "network_retry_minutes",
        lambda v: v["network_retry_minutes"] >= 1,
        "un entero mayor o igual que 1",
    ),
    (
        "block_cooldown_minutes",
        lambda v: v["block_cooldown_minutes"] >= 0,
        "un entero mayor o igual que 0",
    ),
    (
        "block_cooldown_jitter_minutes",
        lambda v: v["block_cooldown_jitter_minutes"] >= 0,
        "un entero mayor o igual que 0",
    ),
    (
        "recovery_rest_minutes",
        lambda v: v["recovery_rest_minutes"] >= 0,
        "un entero mayor o igual que 0",
    ),
    (
        "recovery_rest_jitter_minutes",
        lambda v: v["recovery_rest_jitter_minutes"] >= 0,
        "un entero mayor o igual que 0",
    ),
    (
        "quiet_wake_spread_minutes",
        lambda v: v["quiet_wake_spread_minutes"] >= 0,
        "un entero mayor o igual que 0",
    ),
    (
        "quiet_advance_minutes",
        lambda v: v["quiet_advance_minutes"] >= 0,
        "un entero mayor o igual que 0",
    ),
    (
        "loop_interval_seconds",
        lambda v: v["loop_interval_seconds"] >= MIN_LOOP_INTERVAL_SECONDS,
        f"un entero mayor o igual que {MIN_LOOP_INTERVAL_SECONDS}",
    ),
    (
        "session_days",
        lambda v: v["session_days"] >= 1,
        "un entero mayor o igual que 1",
    ),
    (
        "timezone",
        lambda v: _timezone_is_valid(v["timezone"]),
        "una zona horaria IANA conocida, por ejemplo Europe/Madrid",
    ),
    (
        "wallapop_latitude",
        lambda v: -90 <= v["wallapop_latitude"] <= 90,
        "un número entre -90 y 90",
    ),
    (
        "wallapop_longitude",
        lambda v: -180 <= v["wallapop_longitude"] <= 180,
        "un número entre -180 y 180",
    ),
)


def _read_secret(key_path: Path) -> bytes:
    """Lee y valida la clave de sesión; la deja con permisos 0600."""
    key = key_path.read_bytes()
    if len(key) < SECRET_BYTES:
        raise ConfigError(
            f"La clave secreta {key_path} tiene {len(key)} bytes y necesita al menos "
            f"{SECRET_BYTES}. Bórrala para crear otra; al cambiarla se cierran todas "
            "las sesiones."
        )
    try:
        os.chmod(key_path, 0o600)
    except OSError as exc:
        _log.warning("No se pudieron cerrar los permisos de %s: %s", key_path, exc)
    return key


def load_or_create_secret(data_dir: Path) -> bytes:
    """Devuelve la clave secreta de sesión, creándola si aún no existe."""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    key_path = data_dir / SECRET_FILENAME
    if key_path.exists():
        return _read_secret(key_path)

    key = secrets.token_bytes(SECRET_BYTES)
    descriptor, temporary = tempfile.mkstemp(
        dir=data_dir, prefix=f".{SECRET_FILENAME}."
    )
    temporary_path: str | None = temporary
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(key)
        os.chmod(temporary, 0o600)
        try:
            os.link(temporary, key_path)
        except FileExistsError:
            pass
        except OSError:
            os.replace(temporary, key_path)
            temporary_path = None
    finally:
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass
    return _read_secret(key_path)
