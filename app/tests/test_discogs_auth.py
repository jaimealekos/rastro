"""Pruebas del módulo `discogs_auth` (token personal de la API de Discogs)."""

import pytest

from rastro.discogs_auth import DiscogsAuth
from rastro.fetcher import AuthMissing


class _Post:
    """POST falso: el proveedor de Discogs no debe usarlo."""

    def __call__(self, *args, **kwargs):
        raise AssertionError("DiscogsAuth no debe hacer peticiones POST")


def test_con_token_devuelve_la_cabecera_de_discogs() -> None:
    auth = DiscogsAuth(lambda: "token-de-prueba")
    assert dict(auth.headers(_Post())) == {
        "Authorization": "Discogs token=token-de-prueba"
    }


@pytest.mark.parametrize("token", [None, "", "   "])
def test_sin_token_lanza_authmissing_que_lleva_a_ajustes(token) -> None:
    auth = DiscogsAuth(lambda: token)
    with pytest.raises(AuthMissing, match="Ajustes"):
        auth.headers(_Post())


def test_lee_el_token_en_cada_peticion() -> None:
    token = ["primero"]
    auth = DiscogsAuth(lambda: token[0])
    assert auth.headers(_Post())["Authorization"] == "Discogs token=primero"
    token[0] = "segundo"
    assert auth.headers(_Post())["Authorization"] == "Discogs token=segundo"


def test_invalidate_no_falla_y_sigue_dando_el_token() -> None:
    auth = DiscogsAuth(lambda: "token-fijo")
    auth.invalidate()
    assert auth.headers(_Post())["Authorization"] == "Discogs token=token-fijo"
