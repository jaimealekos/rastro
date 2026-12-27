"""Contraseñas, cookie de sesión y mensajes flash del portal."""

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
import math
import threading

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from itsdangerous import BadSignature, TimestampSigner, URLSafeSerializer

from rastro.web.views import Flash

SESSION_COOKIE = "rastro_session"
FLASH_COOKIE = "rastro_flash"
SECONDS_PER_DAY = 86400
_SESSION_SALT = "session"
_FLASH_SALT = "flash"

# Freno de intentos fallidos de login por dirección de cliente.
LOGIN_FREE_FAILURES = 5
LOGIN_FIRST_WAIT_SECONDS = 30
LOGIN_MAX_WAIT_SECONDS = 15 * 60
LOGIN_FORGET_SECONDS = 24 * 60 * 60
LOGIN_MAX_ADDRESSES = 1000

# Como mucho dos verificaciones argon2 a la vez en todo el portal.
MAX_CONCURRENT_VERIFICATIONS = 2

_HASHER = PasswordHasher()

# Hash de relleno: verificar contra él iguala el tiempo de respuesta cuando el
# usuario no existe y evita filtrar qué nombres están dados de alta.
DUMMY_HASH = _HASHER.hash("rastro-dummy-password")


def hash_password(password: str) -> str:
    """Hash argon2id con los parámetros por defecto de la biblioteca."""
    return _HASHER.hash(password)


_VERIFICATIONS = threading.Semaphore(MAX_CONCURRENT_VERIFICATIONS)


def verify_password(password_hash: str, password: str) -> bool:
    """True si la contraseña corresponde al hash; un hash ilegible es False."""
    with _VERIFICATIONS:
        try:
            return _HASHER.verify(password_hash, password)
        except (VerificationError, InvalidHashError):
            return False


@dataclass
class _LoginRecord:
    failures: int = 0
    blocked_until: float = 0.0
    seen_at: float = 0.0


class LoginLimiter:
    """Cuenta fallos de login por dirección de cliente, en memoria."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._records: OrderedDict[str, _LoginRecord] = OrderedDict()

    def _now(self) -> float:
        return self._clock().timestamp()

    def _prune(self, now: float) -> None:
        while self._records:
            address, record = next(iter(self._records.items()))
            if now - record.seen_at < LOGIN_FORGET_SECONDS:
                break
            del self._records[address]

    def wait_seconds(self, address: str) -> int:
        """Segundos que quedan de espera para esa dirección (0 si puede probar)."""
        with self._lock:
            now = self._now()
            self._prune(now)
            record = self._records.get(address)
            if record is None or record.blocked_until <= now:
                return 0
            return max(1, math.ceil(record.blocked_until - now))

    def record_failure(self, address: str) -> None:
        with self._lock:
            now = self._now()
            self._prune(now)
            record = self._records.get(address)
            if record is None:
                while len(self._records) >= LOGIN_MAX_ADDRESSES:
                    self._records.popitem(last=False)
                record = _LoginRecord()
                self._records[address] = record
            record.failures += 1
            record.seen_at = now
            self._records.move_to_end(address)
            if record.failures > LOGIN_FREE_FAILURES:
                extra = min(record.failures - LOGIN_FREE_FAILURES - 1, 16)
                wait = min(LOGIN_FIRST_WAIT_SECONDS << extra, LOGIN_MAX_WAIT_SECONDS)
                record.blocked_until = now + wait
            else:
                record.blocked_until = 0.0

    def begin_attempt(self, address: str) -> int:
        """Segundos de espera, o 0 y el intento ya contado como fallo hasta que acierte.

        Contarlo antes de verificar impide que muchas peticiones a la vez salten el freno.
        """
        with self._lock:
            wait = self.wait_seconds(address)
            if wait == 0:
                self.record_failure(address)
            return wait

    def record_success(self, address: str) -> None:
        with self._lock:
            self._records.pop(address, None)


class Sessions:
    """Firma y lee la cookie de sesión con caducidad.

    La cookie lleva `<id>:<generación>`; la generación es `users.session_epoch`
    al entrar, y quien la lee la compara con la actual para dar por cerradas
    las sesiones anteriores a un cambio de contraseña.
    """

    def __init__(self, secret: bytes, max_age_days: int) -> None:
        self._signer = TimestampSigner(secret, salt=_SESSION_SALT)
        self._max_age = max_age_days * SECONDS_PER_DAY

    def issue(self, user_id: int, epoch: int) -> str:
        """Valor firmado para la cookie con el id de usuario y su generación."""
        return self._signer.sign(f"{user_id}:{epoch}").decode("ascii")

    def read(self, value: str | None) -> tuple[int, int] | None:
        """(id de usuario, generación), o None si falta, está mal firmada o caducó."""
        if not value:
            return None
        try:
            raw = self._signer.unsign(value, max_age=self._max_age).decode("ascii")
            user_id, epoch = raw.split(":")
            return int(user_id), int(epoch)
        except (BadSignature, ValueError, TypeError, UnicodeDecodeError):
            return None


class Flashes:
    """Serializa la lista de mensajes que viaja de una redirección a la página."""

    def __init__(self, secret: bytes) -> None:
        self._serializer = URLSafeSerializer(secret, salt=_FLASH_SALT)

    def dump(self, flashes: list[Flash]) -> str:
        """Convierte los mensajes en el valor de la cookie."""
        return self._serializer.dumps([asdict(flash) for flash in flashes])

    def load(self, value: str | None) -> list[Flash]:
        """Lista de mensajes, o [] si falta o está mal firmada."""
        if not value:
            return []
        try:
            data = self._serializer.loads(value)
        except BadSignature:
            return []
        if not isinstance(data, list):
            return []
        flashes: list[Flash] = []
        for entry in data:
            if not isinstance(entry, dict) or "kind" not in entry or "text" not in entry:
                return []
            flashes.append(
                Flash(
                    kind=str(entry["kind"]),
                    text=str(entry["text"]),
                    link_href=entry.get("link_href"),
                    link_text=entry.get("link_text"),
                )
            )
        return flashes
