"""Pruebas del módulo `web.auth`: contraseñas, sesiones y mensajes flash."""

from datetime import datetime, timedelta, timezone
import threading
import time

import itsdangerous.timed as timed

from rastro.web import auth as web_auth
from rastro.web.auth import (
    Flashes,
    LoginLimiter,
    Sessions,
    hash_password,
    verify_password,
)
from rastro.web.views import Flash

SECRET = b"x" * 32


def test_hash_password_es_argon2id_y_verifica() -> None:
    password_hash = hash_password("secreta123")

    assert password_hash.startswith("$argon2id$")
    assert verify_password(password_hash, "secreta123") is True
    assert verify_password(password_hash, "otra") is False


def test_verify_password_con_hash_invalido_devuelve_false() -> None:
    assert verify_password("no-es-un-hash", "x") is False


def test_sessions_ida_y_vuelta() -> None:
    sessions = Sessions(SECRET, 30)

    assert sessions.read(sessions.issue(7, 2)) == (7, 2)


def test_sessions_cookie_antigua_sin_generacion_devuelve_none() -> None:
    sessions = Sessions(SECRET, 30)
    antigua = sessions._signer.sign("7").decode("ascii")

    assert sessions.read(antigua) is None


def test_sessions_ausente_manipulada_o_ajena_devuelve_none() -> None:
    sessions = Sessions(SECRET, 30)

    assert sessions.read(None) is None
    assert sessions.read("") is None
    assert sessions.read(sessions.issue(3, 0) + "x") is None
    assert sessions.read(Sessions(b"y" * 32, 30).issue(3, 0)) is None


def test_sessions_caducadas_devuelven_none(monkeypatch) -> None:
    reloj = {"t": 1000}

    class RelojFalso:
        @staticmethod
        def time() -> int:
            return reloj["t"]

    monkeypatch.setattr(timed, "time", RelojFalso)
    sessions = Sessions(SECRET, 0)
    value = sessions.issue(1, 0)

    reloj["t"] = 1001

    assert sessions.read(value) is None


def test_flashes_ida_y_vuelta() -> None:
    flashes = Flashes(SECRET)
    original = [Flash("error", "vaya"), Flash("info", "hola", "/x", "ir")]

    assert flashes.load(flashes.dump(original)) == original


def test_flashes_ausentes_manipuladas_o_ajenas() -> None:
    flashes = Flashes(SECRET)
    value = flashes.dump([Flash("info", "x")])

    assert flashes.load(None) == []
    assert flashes.load("") == []
    assert flashes.load(value + "z") == []
    assert Flashes(b"z" * 32).load(value) == []


# --- freno de intentos de login (paquete D) -------------------------------


class _Reloj:
    def __init__(self) -> None:
        self.ahora = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.ahora


def test_login_limiter_cinco_libres_despues_espera_que_se_dobla() -> None:
    reloj = _Reloj()
    limiter = LoginLimiter(reloj)

    for _ in range(5):
        limiter.record_failure("1.2.3.4")
        assert limiter.wait_seconds("1.2.3.4") == 0

    limiter.record_failure("1.2.3.4")
    assert limiter.wait_seconds("1.2.3.4") == 30
    reloj.ahora += timedelta(seconds=29)
    assert limiter.wait_seconds("1.2.3.4") == 1
    reloj.ahora += timedelta(seconds=1)
    assert limiter.wait_seconds("1.2.3.4") == 0

    esperas = [30]
    for _ in range(7):
        limiter.record_failure("1.2.3.4")
        espera = limiter.wait_seconds("1.2.3.4")
        esperas.append(espera)
        reloj.ahora += timedelta(seconds=espera)
    assert esperas == [30, 60, 120, 240, 480, 900, 900, 900]


def test_login_limiter_acierto_borra_y_olvida_a_las_24_horas() -> None:
    reloj = _Reloj()
    limiter = LoginLimiter(reloj)
    for _ in range(6):
        limiter.record_failure("1.2.3.4")
    assert limiter.wait_seconds("1.2.3.4") == 30

    limiter.record_success("1.2.3.4")
    assert limiter.wait_seconds("1.2.3.4") == 0
    for _ in range(5):
        limiter.record_failure("1.2.3.4")
        assert limiter.wait_seconds("1.2.3.4") == 0

    limiter.record_failure("1.2.3.4")
    assert limiter.wait_seconds("1.2.3.4") == 30
    reloj.ahora += timedelta(hours=24)
    assert limiter.wait_seconds("1.2.3.4") == 0


def test_login_limiter_tope_de_mil_direcciones_tira_las_mas_antiguas() -> None:
    reloj = _Reloj()
    limiter = LoginLimiter(reloj)
    for numero in range(1000):
        for _ in range(6):
            limiter.record_failure(str(numero))
    for _ in range(6):
        limiter.record_failure("nueva")
    assert limiter.wait_seconds("0") == 0
    assert limiter.wait_seconds("1") == 30
    assert limiter.wait_seconds("nueva") == 30


def test_verify_password_como_mucho_dos_argon2_a_la_vez(monkeypatch) -> None:
    estado = {"activas": 0, "max": 0}
    cerrojo = threading.Lock()
    pareja = threading.Barrier(2, timeout=2)

    class HasherLento:
        def verify(self, password_hash: str, password: str) -> bool:
            with cerrojo:
                estado["activas"] += 1
                estado["max"] = max(estado["max"], estado["activas"])
            pareja.wait()
            time.sleep(0.01)
            with cerrojo:
                estado["activas"] -= 1
            return True

    monkeypatch.setattr(web_auth, "_HASHER", HasherLento())
    hilos = [
        threading.Thread(target=web_auth.verify_password, args=("h", "p"))
        for _ in range(4)
    ]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join()

    assert estado["max"] <= 2
    assert estado["max"] == 2


def test_login_limiter_intentos_a_la_vez_no_saltan_el_freno() -> None:
    limiter = LoginLimiter(_Reloj())
    esperas = [limiter.begin_attempt("1.2.3.4") for _ in range(30)]
    assert esperas == [0] * 6 + [30] * 24
    limiter.record_success("1.2.3.4")
    assert limiter.begin_attempt("1.2.3.4") == 0
