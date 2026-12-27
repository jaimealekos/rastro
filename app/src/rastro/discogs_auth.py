"""Credenciales de Discogs: token personal de la API oficial."""

from collections.abc import Callable, Mapping

from rastro.fetcher import AuthMissing, Response

# Clave de la tabla `settings` (la escribe el portal; el token nunca se devuelve).
SETTING_DISCOGS_TOKEN = "discogs_token"

_NO_TOKEN = "Falta el token de Discogs: ponlo en Ajustes"


class DiscogsAuth:
    """Proveedor de credenciales de Discogs: cabecera con el token personal."""

    def __init__(self, credentials: Callable[[], str | None]) -> None:
        self._credentials = credentials

    def headers(
        self, post: Callable[[str, Mapping[str, str], Mapping[str, str]], Response]
    ) -> Mapping[str, str]:
        """Cabecera de autorización; sin token, `AuthMissing` que lleva a Ajustes."""
        token = (self._credentials() or "").strip()
        if not token:
            raise AuthMissing(_NO_TOKEN)
        return {"Authorization": f"Discogs token={token}"}

    def invalidate(self) -> None:
        """Sin caché: el token se relee de Ajustes en cada petición."""
