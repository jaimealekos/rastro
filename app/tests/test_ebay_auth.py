"""Pruebas del módulo `ebay_auth` (token OAuth de aplicación)."""

import base64
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from rastro.ebay_auth import EbayAuth
from rastro.fetcher import AuthMissing, NetworkError, Response

_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ebay"
_FIXED = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
_EXPIRES_IN = 7200  # `expires_in` de `token.json`
_HEADERS = {
    "Authorization": "Bearer v^1.1#token-de-prueba",
    "X-EBAY-C-MARKETPLACE-ID": "EBAY_ES",
}


class _Clock:
    """Reloj falso que se puede adelantar a mano."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _Post:
    """POST falso: guarda las llamadas y devuelve siempre la misma respuesta."""

    def __init__(self, response: Response) -> None:
        self.response = response
        self.calls: list[tuple[str, dict, dict]] = []

    def __call__(self, url, headers, data) -> Response:
        self.calls.append((url, dict(headers), dict(data)))
        return self.response


def _token_response(status: int = 200) -> Response:
    """Respuesta del endpoint de token con el fixture."""
    text = (_FIXTURES / "token.json").read_text(encoding="utf-8")
    return Response(
        status=status,
        text=text,
        url="https://api.ebay.com/identity/v1/oauth2/token",
    )


def test_sin_credenciales_lanza_authmissing_sin_pedir_token() -> None:
    post = _Post(_token_response())
    auth = EbayAuth(lambda: None, _Clock(_FIXED))
    with pytest.raises(AuthMissing, match="Faltan las credenciales de eBay"):
        auth.headers(post)
    assert post.calls == []


def test_pide_token_una_vez_y_lo_reutiliza() -> None:
    post = _Post(_token_response())
    auth = EbayAuth(lambda: ("app", "cert"), _Clock(_FIXED))
    assert dict(auth.headers(post)) == _HEADERS
    assert dict(auth.headers(post)) == _HEADERS
    assert len(post.calls) == 1


def test_peticion_del_token_con_basic_y_formulario() -> None:
    post = _Post(_token_response())
    auth = EbayAuth(lambda: ("app-id", "cert-id"), _Clock(_FIXED))
    auth.headers(post)
    url, headers, data = post.calls[0]
    basic = base64.b64encode(b"app-id:cert-id").decode()
    assert url == "https://api.ebay.com/identity/v1/oauth2/token"
    assert headers == {
        "Authorization": f"Basic {basic}",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    assert data == {
        "grant_type": "client_credentials",
        "scope": "https://api.ebay.com/oauth/api_scope",
    }


def test_no_renueva_a_mas_de_5_minutos_de_caducar() -> None:
    clock = _Clock(_FIXED)
    post = _Post(_token_response())
    auth = EbayAuth(lambda: ("app", "cert"), clock)
    auth.headers(post)
    clock.now = _FIXED + timedelta(seconds=_EXPIRES_IN - 6 * 60)
    auth.headers(post)
    assert len(post.calls) == 1


def test_renueva_dentro_de_los_5_minutos() -> None:
    clock = _Clock(_FIXED)
    post = _Post(_token_response())
    auth = EbayAuth(lambda: ("app", "cert"), clock)
    auth.headers(post)
    clock.now = _FIXED + timedelta(seconds=_EXPIRES_IN - 4 * 60)
    auth.headers(post)
    assert len(post.calls) == 2


def test_invalidate_fuerza_otro_token() -> None:
    post = _Post(_token_response())
    auth = EbayAuth(lambda: ("app", "cert"), _Clock(_FIXED))
    auth.headers(post)
    auth.invalidate()
    auth.headers(post)
    assert len(post.calls) == 2


def test_cambiar_credenciales_fuerza_otro_token() -> None:
    pair = ["app", "cert"]
    post = _Post(_token_response())
    auth = EbayAuth(lambda: (pair[0], pair[1]), _Clock(_FIXED))
    auth.headers(post)
    auth.headers(post)
    assert len(post.calls) == 1
    pair[1] = "otro-cert"
    auth.headers(post)
    assert len(post.calls) == 2
    basic = base64.b64encode(b"app:otro-cert").decode()
    assert post.calls[1][1]["Authorization"] == f"Basic {basic}"


def test_token_rechazado_lanza_authmissing() -> None:
    post = _Post(_token_response(status=401))
    auth = EbayAuth(lambda: ("app", "cert"), _Clock(_FIXED))
    with pytest.raises(AuthMissing, match=r"eBay rechazó las credenciales \(estado 401\)"):
        auth.headers(post)


@pytest.mark.parametrize("status", [429, 500, 503, 599])
def test_token_estado_temporal_lanza_network_error(status: int) -> None:
    post = _Post(_token_response(status=status))
    auth = EbayAuth(lambda: ("app", "cert"), _Clock(_FIXED))
    with pytest.raises(NetworkError, match=str(status)):
        auth.headers(post)


@pytest.mark.parametrize("status", [400, 403, 404])
def test_token_otro_estado_sigue_siendo_authmissing(status: int) -> None:
    post = _Post(_token_response(status=status))
    auth = EbayAuth(lambda: ("app", "cert"), _Clock(_FIXED))
    with pytest.raises(AuthMissing, match=str(status)):
        auth.headers(post)
