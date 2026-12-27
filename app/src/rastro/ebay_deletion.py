"""Avisos de eBay de cuentas borradas: verificación y borrado de datos."""

import base64
import binascii
import hashlib
import json
import re
import secrets
import threading
from collections.abc import Callable
from datetime import datetime, timedelta

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from rastro.fetcher import AuthMissing, NetworkError, Response, Transport

# Clave de la tabla `settings` con el token de verificación del reto.
SETTING_EBAY_DELETION_TOKEN = "ebay_deletion_token"

_TOPIC = "MARKETPLACE_ACCOUNT_DELETION"
_PUBLIC_KEY_URL = "https://api.ebay.com/commerce/notification/v1/public_key/"
_KID_RE = re.compile(r"[0-9A-Za-z-]{1,64}")
_KEY_TTL = timedelta(minutes=60)
_MAX_KEYS = 32
_KEY_REJECT_COOLDOWN = timedelta(seconds=60)
# La cabecera real ronda los 250 caracteres; el tope evita JSON anidado hostil.
_MAX_HEADER_CHARS = 2048
_PEM_RE = re.compile(
    r"-----BEGIN (?:EC )?PUBLIC KEY-----\s*(.*?)\s*-----END (?:EC )?PUBLIC KEY-----",
    re.DOTALL,
)


class InvalidNotice(Exception):
    """Aviso de eBay con firma o contenido no válidos."""


class KeyUnavailable(Exception):
    """No se pudo obtener la clave pública de eBay."""


def verification_token(db) -> str:
    """Devuelve el token de verificación guardado; lo crea si no existe."""
    token = db.get_setting(SETTING_EBAY_DELETION_TOKEN)
    if token:
        return token
    token = secrets.token_urlsafe(48)
    db.set_setting(SETTING_EBAY_DELETION_TOKEN, token)
    return token


def challenge_response(code: str, token: str, endpoint: str) -> str:
    """SHA-256 en hexadecimal de `code + token + endpoint`."""
    return hashlib.sha256(f"{code}{token}{endpoint}".encode("utf-8")).hexdigest()


def _parse_header(signature_header: str | None) -> tuple[str, str]:
    """Valida la cabecera y devuelve `(kid, signature)`."""
    if not signature_header:
        raise InvalidNotice("Falta la cabecera de firma del aviso")
    if len(signature_header) > _MAX_HEADER_CHARS:
        raise InvalidNotice("La cabecera de firma del aviso es demasiado larga")
    try:
        raw = base64.b64decode(signature_header, validate=True)
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise InvalidNotice("La cabecera de firma del aviso no es legible") from exc
    if not isinstance(payload, dict):
        raise InvalidNotice("La cabecera de firma del aviso no es legible")
    kid = payload.get("kid")
    signature = payload.get("signature")
    if not isinstance(kid, str) or not isinstance(signature, str):
        raise InvalidNotice("La cabecera de firma del aviso no es legible")
    if _KID_RE.fullmatch(kid) is None:
        raise InvalidNotice("El identificador de clave del aviso no es válido")
    return kid, signature


def _load_public_key(key_text: str) -> ec.EllipticCurvePublicKey:
    """Carga la clave PEM de una línea de eBay poniendo los saltos necesarios."""
    if not isinstance(key_text, str):
        raise ValueError("la clave no es texto")
    match = _PEM_RE.search(key_text)
    if match is None:
        raise ValueError("la clave no es PEM")
    body = re.sub(r"\s+", "", match.group(1))
    if not body:
        raise ValueError("la clave PEM está vacía")
    pem = (
        "-----BEGIN PUBLIC KEY-----\n"
        f"{body}\n"
        "-----END PUBLIC KEY-----\n"
    ).encode("ascii")
    key = serialization.load_pem_public_key(pem)
    if not isinstance(key, ec.EllipticCurvePublicKey):
        raise ValueError("la clave no es ECDSA")
    return key


class DeletionNotices:
    """Verifica los avisos de eBay y borra los datos del vendedor afectado."""

    def __init__(
        self,
        db,
        auth,
        transport: Transport,
        clock: Callable[[], datetime],
        timeout: float,
    ) -> None:
        self._db = db
        self._auth = auth
        self._transport = transport
        self._clock = clock
        self._timeout = timeout
        self._lock = threading.Lock()
        self._keys: dict[str, tuple[ec.EllipticCurvePublicKey, datetime]] = {}
        self._rejected_until: datetime | None = None

    def handle(self, body: bytes, signature_header: str | None) -> int:
        """Verifica el aviso, borra los datos que coincidan y devuelve las filas."""
        kid, signature = _parse_header(signature_header)
        key = self._public_key(kid)
        self._verify(key, body, signature)
        names = self._names(body)
        deleted = self._db.delete_seller_data("ebay", names)
        if deleted:
            self._db.add_event(
                "info",
                f"eBay avisa de una cuenta cerrada: {deleted} datos suyos borrados",
                self._clock(),
            )
        return deleted

    def _public_key(self, kid: str) -> ec.EllipticCurvePublicKey:
        """Clave en memoria o pedida a eBay, sin acumular hilos en espera.

        Si ya hay otra petición en curso se rinde al momento (eBay reintenta): la
        ruta es pública y un goteo de avisos falsos no debe agotar los hilos del portal.
        """
        now = self._clock()
        cached = self._keys.get(kid)
        if cached is not None and now - cached[1] < _KEY_TTL:
            return cached[0]
        rejected_until = self._rejected_until
        # Una clave conocida y caducada sí se renueva: claves falsas no frenan avisos auténticos.
        if cached is None and rejected_until is not None and now < rejected_until:
            raise KeyUnavailable(
                "eBay rechazó hace poco una clave pública; reintenta más tarde"
            )
        if not self._lock.acquire(blocking=False):
            raise KeyUnavailable("Ya hay otra petición de clave a eBay en curso")
        try:
            key = self._fetch_key(kid)
            if kid in self._keys:
                del self._keys[kid]
            while len(self._keys) >= _MAX_KEYS:
                del self._keys[next(iter(self._keys))]
            self._keys[kid] = (key, now)
            self._rejected_until = None
            return key
        finally:
            self._lock.release()

    def _fetch_key(self, kid: str) -> ec.EllipticCurvePublicKey:
        def post(url: str, headers, data) -> Response:
            return self._transport.post(url, self._timeout, headers, data)

        try:
            headers = self._auth.headers(post)
            response = self._transport.get(
                f"{_PUBLIC_KEY_URL}{kid}", self._timeout, headers
            )
        except (AuthMissing, NetworkError) as exc:
            raise KeyUnavailable(
                "No se pudo obtener la clave pública de eBay: fallo de credenciales o de red"
            ) from exc
        if response.status in (401, 403):
            self._auth.invalidate()
            raise KeyUnavailable(
                f"No se pudo obtener la clave pública de eBay (estado {response.status})"
            )
        if response.status == 429 or 500 <= response.status <= 599:
            raise KeyUnavailable(
                f"No se pudo obtener la clave pública de eBay (estado {response.status})"
            )
        if 400 <= response.status <= 499:
            self._rejected_until = self._clock() + _KEY_REJECT_COOLDOWN
            raise InvalidNotice("eBay no conoce la clave pública del aviso")
        if response.status != 200:
            raise KeyUnavailable(
                f"No se pudo obtener la clave pública de eBay (estado {response.status})"
            )
        try:
            payload = json.loads(response.text)
            key_text = payload["key"]
            return _load_public_key(key_text)
        except (ValueError, TypeError, KeyError) as exc:
            raise KeyUnavailable("La clave pública de eBay no es legible") from exc

    @staticmethod
    def _verify(
        key: ec.EllipticCurvePublicKey, body: bytes, signature: str
    ) -> None:
        try:
            signature_bytes = base64.b64decode(signature, validate=True)
            key.verify(signature_bytes, body, ec.ECDSA(hashes.SHA1()))
        except (ValueError, binascii.Error, InvalidSignature) as exc:
            raise InvalidNotice("La firma del aviso de eBay no es válida") from exc

    @staticmethod
    def _names(body: bytes) -> list[str]:
        try:
            message = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise InvalidNotice("El aviso de eBay no es JSON válido") from exc
        if not isinstance(message, dict):
            raise InvalidNotice("El aviso de eBay no tiene la forma esperada")
        metadata = message.get("metadata")
        notification = message.get("notification")
        if not isinstance(metadata, dict) or metadata.get("topic") != _TOPIC:
            raise InvalidNotice("El aviso de eBay no es de borrado de cuenta")
        if not isinstance(notification, dict):
            raise InvalidNotice("El aviso de eBay no trae datos de la notificación")
        data = notification.get("data")
        if not isinstance(data, dict):
            raise InvalidNotice("El aviso de eBay no trae los datos de la cuenta")
        names = [
            value
            for value in (data.get("username"), data.get("userId"))
            if isinstance(value, str) and value
        ]
        if not names:
            raise InvalidNotice("El aviso de eBay no identifica ninguna cuenta")
        return names
