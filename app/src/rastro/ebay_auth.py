"""Credenciales de eBay: token OAuth de aplicación (`client_credentials`)."""

import base64
import json
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta

from rastro.fetcher import AuthMissing, NetworkError, Response

# Claves de la tabla `settings` (las escribe el portal; el Cert ID nunca se devuelve).
SETTING_EBAY_APP_ID = "ebay_app_id"
SETTING_EBAY_CERT_ID = "ebay_cert_id"

_TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
_SCOPE = "https://api.ebay.com/oauth/api_scope"
_MARKETPLACE_ID = "EBAY_ES"
_RENEW_MARGIN = timedelta(minutes=5)
_NO_CREDENTIALS = (
    "Faltan las credenciales de eBay: ponlas en Ajustes (App ID y Cert ID)"
)


class EbayAuth:
    """Proveedor de credenciales de eBay: pide y guarda el token de aplicación."""

    def __init__(
        self,
        credentials: Callable[[], tuple[str, str] | None],
        clock: Callable[[], datetime],
    ) -> None:
        self._credentials = credentials
        self._clock = clock
        self._token: str | None = None
        self._expires_at: datetime | None = None
        self._used_credentials: tuple[str, str] | None = None

    def headers(
        self, post: Callable[[str, Mapping[str, str], Mapping[str, str]], Response]
    ) -> Mapping[str, str]:
        """Cabeceras de autorización; pide un token si no hay o está a punto de caducar."""
        credentials = self._credentials()
        if credentials is None:
            raise AuthMissing(_NO_CREDENTIALS)
        now = self._clock()
        if not self._token_is_valid(credentials, now):
            self._request_token(post, credentials, now)
        return {
            "Authorization": f"Bearer {self._token}",
            "X-EBAY-C-MARKETPLACE-ID": _MARKETPLACE_ID,
        }

    def invalidate(self) -> None:
        """Olvida el token guardado para forzar uno nuevo en la próxima petición."""
        self._token = None
        self._expires_at = None
        self._used_credentials = None

    def _token_is_valid(
        self, credentials: tuple[str, str], now: datetime
    ) -> bool:
        """True si hay token, es de estas credenciales y le quedan más de 5 minutos."""
        return (
            self._token is not None
            and self._used_credentials == credentials
            and self._expires_at is not None
            and now < self._expires_at - _RENEW_MARGIN
        )

    def _request_token(
        self,
        post: Callable[[str, Mapping[str, str], Mapping[str, str]], Response],
        credentials: tuple[str, str],
        now: datetime,
    ) -> None:
        """Pide un token nuevo; el estado 200 lo guarda y cualquier otro es un fallo."""
        app_id, cert_id = credentials
        basic = base64.b64encode(f"{app_id}:{cert_id}".encode()).decode()
        response = post(
            _TOKEN_URL,
            {
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            {
                "grant_type": "client_credentials",
                "scope": _SCOPE,
            },
        )
        if response.status != 200:
            if response.status == 429 or 500 <= response.status <= 599:
                raise NetworkError(
                    "eBay no está disponible para pedir el token "
                    f"(estado {response.status}); reintenta más tarde"
                )
            raise AuthMissing(
                f"eBay rechazó las credenciales (estado {response.status}): "
                "revísalas en Ajustes"
            )
        try:
            data = json.loads(response.text)
            token = data["access_token"]
            expires_in = int(data["expires_in"])
        except (ValueError, TypeError, KeyError) as exc:
            raise AuthMissing(
                "eBay no devolvió un token válido: revisa las credenciales en Ajustes"
            ) from exc
        self._token = token
        self._expires_at = now + timedelta(seconds=expires_in)
        self._used_credentials = credentials
