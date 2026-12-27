"""Pruebas del módulo `ebay_deletion` (avisos de cuentas borradas de eBay)."""

import base64
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from rastro.db import Database
from rastro.ebay_deletion import (
    SETTING_EBAY_DELETION_TOKEN,
    DeletionNotices,
    InvalidNotice,
    KeyUnavailable,
    challenge_response,
    verification_token,
)
from rastro.fetcher import AuthMissing, NetworkError, Response
from rastro.searches.base import Listing

_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ebay"
_FIXED = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
_TIMEOUT = 30.0
_KID = "9936261a-7d7b-4621-a0f1-96ccb428af49"


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _Auth:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.invalidations = 0

    def headers(self, post):
        if self.error is not None:
            raise self.error
        return {"Authorization": "Bearer token-de-prueba"}

    def invalidate(self) -> None:
        self.invalidations += 1


class _Transport:
    def __init__(self, response: Response | None = None, error: Exception | None = None) -> None:
        self.response = response
        self.error = error
        self.calls: list[tuple[str, float, dict]] = []

    def get(self, url: str, timeout: float, headers=None) -> Response:
        self.calls.append((url, timeout, dict(headers or {})))
        if self.error is not None:
            raise self.error
        assert self.response is not None
        return self.response

    def post(self, url: str, timeout: float, headers, data) -> Response:
        raise AssertionError("handle no debe hacer POST directo")


def _fixture_case(name: str) -> dict:
    data = json.loads((_FIXTURES / "account_deletion.json").read_text(encoding="utf-8"))
    return data[name]


def _body(case: dict) -> bytes:
    return json.dumps(case["message"], separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _key_response(case: dict) -> Response:
    return Response(
        status=200,
        text=json.dumps(case["response"]),
        url=f"https://api.ebay.com/commerce/notification/v1/public_key/{case['public_key']}",
    )


def _database(tmp_path: Path) -> Database:
    database = Database(tmp_path / "data" / "test.db")
    database.init()
    return database


def _notice(
    *,
    username: str | None = "test_user",
    user_id: str | None = "ma8vp1jySJC",
    topic: str = "MARKETPLACE_ACCOUNT_DELETION",
    with_data: bool = True,
) -> dict:
    data: dict[str, object] = {}
    if username is not None:
        data["username"] = username
    if user_id is not None:
        data["userId"] = user_id
    notification: dict[str, object] = {
        "notificationId": "n-1",
        "eventDate": "2021-03-19T20:43:59.462Z",
        "publishDate": "2021-03-19T20:43:59.679Z",
        "publishAttemptCount": 1,
    }
    if with_data:
        notification["data"] = data
    return {
        "metadata": {
            "topic": topic,
            "schemaVersion": "1.0",
            "deprecated": False,
        },
        "notification": notification,
    }


def _signed(message: dict, kid: str = "kid-nuevo") -> tuple[bytes, str, Response]:
    """Cuerpo, cabecera y respuesta de clave con una firma ECDSA-SHA1 válida."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    body = json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    signature = private_key.sign(body, ec.ECDSA(hashes.SHA1()))
    header = base64.b64encode(
        json.dumps(
            {"kid": kid, "signature": base64.b64encode(signature).decode("ascii")}
        ).encode("utf-8")
    ).decode("ascii")
    pem = private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("ascii")
    key_text = pem.replace("\n", "")
    response = Response(
        status=200,
        text=json.dumps({"key": key_text}),
        url=f"https://api.ebay.com/commerce/notification/v1/public_key/{kid}",
    )
    return body, header, response


def _add_result(database: Database, search_id: int, listing_id: str, seller: str) -> None:
    database.add_search_result(
        search_id,
        Listing(
            listing_id,
            "Anuncio",
            f"https://es.ebay.com/{listing_id}",
            1000,
            None,
            seller,
            False,
            None,
            None,
            None,
        ),
        first_seen_at=_FIXED,
        in_baseline=False,
        relist_of=None,
        reappeared=False,
        filtered=False,
    )


def _search(database: Database, source_id: str):
    return database.add_search(
        source_id,
        "tintin",
        min_price_cents=None,
        max_price_cents=None,
        category=None,
        excluded_words="",
        refresh_hours=None,
        next_check_at=_FIXED,
        now=_FIXED,
    )


def _seed(database: Database):
    ebay = _search(database, "ebay")
    wallapop = _search(database, "wallapop")
    _add_result(database, ebay.id, "1", "TEST_USER")
    _add_result(database, ebay.id, "2", "ma8vp1jySJC")
    _add_result(database, ebay.id, "3", "otro")
    _add_result(database, wallapop.id, "1", "test_user")
    database.add_blocked_seller("ebay", "Test_User", None, _FIXED)
    database.add_blocked_seller("wallapop", "test_user", None, _FIXED)
    return ebay, wallapop


def _notices(
    database: Database,
    transport: _Transport,
    *,
    auth: _Auth | None = None,
    clock: _Clock | None = None,
) -> DeletionNotices:
    return DeletionNotices(
        database, auth or _Auth(), transport, clock or _Clock(_FIXED), _TIMEOUT
    )


def test_valid_borra_solo_ebay_y_anota_evento_sin_nombre(tmp_path: Path, caplog) -> None:
    database = _database(tmp_path)
    ebay, wallapop = _seed(database)
    case = _fixture_case("VALID")
    transport = _Transport(_key_response(case))

    deleted = _notices(database, transport).handle(_body(case), case["signature"])

    assert deleted == 3
    assert [row.listing_id for row in database.list_search_results(ebay.id)] == ["3"]
    assert [row.listing_id for row in database.list_search_results(wallapop.id)] == ["1"]
    assert [(b.source_id, b.seller) for b in database.list_blocked_sellers()] == [
        ("wallapop", "test_user")
    ]
    events = database.list_events()
    assert len(events) == 1
    assert events[0].level == "info"
    assert events[0].message == "eBay avisa de una cuenta cerrada: 3 datos suyos borrados"
    assert "test_user" not in events[0].message
    assert "ma8vp1jySJC" not in events[0].message
    assert "test_user" not in caplog.text
    assert "ma8vp1jySJC" not in caplog.text
    url, timeout, headers = transport.calls[0]
    assert url == f"https://api.ebay.com/commerce/notification/v1/public_key/{_KID}"
    assert timeout == _TIMEOUT
    assert headers == {"Authorization": "Bearer token-de-prueba"}


def test_valid_sin_filas_no_escribe_evento(tmp_path: Path) -> None:
    database = _database(tmp_path)
    case = _fixture_case("VALID")
    transport = _Transport(_key_response(case))

    assert _notices(database, transport).handle(_body(case), case["signature"]) == 0
    assert database.list_events() == []


def test_firma_que_no_casa_y_cuerpo_cambiado_no_borran(tmp_path: Path) -> None:
    database = _database(tmp_path)
    ebay, _ = _seed(database)
    mismatch = _fixture_case("SIGNATURE_MISMATCH")
    transport = _Transport(_key_response(mismatch))
    with pytest.raises(InvalidNotice):
        _notices(database, transport).handle(_body(mismatch), mismatch["signature"])
    assert len(database.list_search_results(ebay.id)) == 3

    case = _fixture_case("VALID")
    changed = _body(case)
    changed = changed[:-1] + (b" " if changed[-1:] != b" " else b"\n")
    transport = _Transport(_key_response(case))
    with pytest.raises(InvalidNotice):
        _notices(database, transport).handle(changed, case["signature"])
    assert len(database.list_search_results(ebay.id)) == 3
    assert len(database.list_blocked_sellers()) == 2


def test_token_estable_y_reto_con_orden_y_endpoint_exactos(tmp_path: Path) -> None:
    database = _database(tmp_path)
    token = verification_token(database)
    assert re.fullmatch(r"[A-Za-z0-9_-]{64}", token) is not None
    assert verification_token(database) == token
    assert database.get_setting(SETTING_EBAY_DELETION_TOKEN) == token

    expected = hashlib.sha256(
        b"codigo-reto" + token.encode() + b"https://avisos.example.org/rastro/ebay"
    ).hexdigest()
    assert (
        challenge_response(
            "codigo-reto", token, "https://avisos.example.org/rastro/ebay"
        )
        == expected
    )
    assert (
        challenge_response(
            "codigo-reto", token, "https://avisos.example.org/rastro/ebay/"
        )
        != expected
    )


def test_clave_pedida_una_vez_en_sesenta_minutos_por_kid(tmp_path: Path) -> None:
    database = _database(tmp_path)
    _seed(database)
    case = _fixture_case("VALID")
    transport = _Transport(_key_response(case))
    clock = _Clock(_FIXED)
    notices = _notices(database, transport, clock=clock)

    notices.handle(_body(case), case["signature"])
    notices.handle(_body(case), case["signature"])
    assert len(transport.calls) == 1

    clock.now = _FIXED + timedelta(minutes=59)
    notices.handle(_body(case), case["signature"])
    assert len(transport.calls) == 1

    clock.now = _FIXED + timedelta(minutes=61)
    notices.handle(_body(case), case["signature"])
    assert len(transport.calls) == 2


@pytest.mark.parametrize("kid", ["../x", "a/b", "a b", "", "x" * 65, "kid.1"])
def test_kid_invalido_no_provoca_peticion(tmp_path: Path, kid: str) -> None:
    database = _database(tmp_path)
    transport = _Transport(_key_response(_fixture_case("VALID")))
    header = base64.b64encode(
        json.dumps({"kid": kid, "signature": "AAAA"}).encode("utf-8")
    ).decode("ascii")
    with pytest.raises(InvalidNotice):
        _notices(database, transport).handle(b"{}", header)
    assert transport.calls == []


@pytest.mark.parametrize(
    "header",
    [
        None,
        "no-es-base64",
        base64.b64encode(b"no-es-json").decode("ascii"),
        base64.b64encode(b"[]").decode("ascii"),
        base64.b64encode(json.dumps({"kid": _KID}).encode()).decode("ascii"),
        base64.b64encode(json.dumps({"signature": "AAAA"}).encode()).decode("ascii"),
    ],
)
def test_cabecera_ausente_o_ilegible_es_invalid_notice(
    tmp_path: Path, header: str | None
) -> None:
    database = _database(tmp_path)
    transport = _Transport(_key_response(_fixture_case("VALID")))
    with pytest.raises(InvalidNotice):
        _notices(database, transport).handle(b"{}", header)
    assert transport.calls == []


@pytest.mark.parametrize(
    ("auth_error", "status", "expected", "invalidates"),
    [
        (AuthMissing("faltan credenciales"), None, KeyUnavailable, 0),
        (None, "network", KeyUnavailable, 0),
        (None, 401, KeyUnavailable, 1),
        (None, 403, KeyUnavailable, 1),
        (None, 429, KeyUnavailable, 0),
        (None, 500, KeyUnavailable, 0),
        (None, 404, InvalidNotice, 0),
        (None, 400, InvalidNotice, 0),
        (None, "ilegible", KeyUnavailable, 0),
        (None, "sin-clave", KeyUnavailable, 0),
        (None, "pem-malo", KeyUnavailable, 0),
    ],
)
def test_fallos_al_pedir_la_clave(
    tmp_path: Path, auth_error, status, expected, invalidates
) -> None:
    database = _database(tmp_path)
    case = _fixture_case("VALID")
    auth = _Auth(auth_error)
    if status is None:
        transport = _Transport(_key_response(case))
    elif status == "network":
        transport = _Transport(error=NetworkError("sin red"))
    elif status == "ilegible":
        transport = _Transport(Response(200, "no es json", url="https://x"))
    elif status == "sin-clave":
        transport = _Transport(Response(200, "{}", url="https://x"))
    elif status == "pem-malo":
        transport = _Transport(Response(200, json.dumps({"key": "no pem"}), url="https://x"))
    else:
        transport = _Transport(Response(status, "{}", url="https://x"))

    with pytest.raises(expected):
        _notices(database, transport, auth=auth).handle(_body(case), case["signature"])
    assert auth.invalidations == invalidates


@pytest.mark.parametrize(
    "message",
    [
        _notice(topic="OTRO_TEMA"),
        _notice(with_data=False),
        _notice(username=None, user_id=None),
        _notice(username="", user_id=""),
        _notice(username=123, user_id=None),  # type: ignore[arg-type]
    ],
)
def test_contenido_no_valido_es_invalid_notice(tmp_path: Path, message: dict) -> None:
    database = _database(tmp_path)
    _seed(database)
    body, header, key_response = _signed(message)
    with pytest.raises(InvalidNotice):
        _notices(database, _Transport(key_response)).handle(body, header)
    assert len(database.list_search_results(_search_existing(database, "ebay").id)) == 3
    assert len(database.list_blocked_sellers()) == 2


def _search_existing(database: Database, source_id: str):
    return next(search for search in database.list_searches() if search.source_id == source_id)


def test_borra_con_solo_username_o_solo_userid(tmp_path: Path) -> None:
    database = _database(tmp_path)
    ebay, _ = _seed(database)

    body, header, key_response = _signed(_notice(username="TEST_USER", user_id=None))
    assert _notices(database, _Transport(key_response)).handle(body, header) == 2
    assert sorted(row.listing_id for row in database.list_search_results(ebay.id)) == [
        "2",
        "3",
    ]

    body, header, key_response = _signed(
        _notice(username=None, user_id="MA8VP1JYSJC"), kid="kid-2"
    )
    assert _notices(database, _Transport(key_response)).handle(body, header) == 1
    assert [row.listing_id for row in database.list_search_results(ebay.id)] == ["3"]


def test_cabecera_con_json_anidado_hostil_es_aviso_invalido(tmp_path: Path) -> None:
    db = Database(tmp_path / "r.db")
    db.init()
    transport = _Transport()
    notices = DeletionNotices(db, _Auth(), transport, _Clock(_FIXED), _TIMEOUT)
    header = base64.b64encode(b"[" * 20000).decode()
    with pytest.raises(InvalidNotice):
        notices.handle(b"{}", header)
    assert transport.calls == []


def test_con_otra_peticion_de_clave_en_curso_no_espera(tmp_path: Path) -> None:
    db = Database(tmp_path / "r.db")
    db.init()
    header = _fixture_case("VALID")["signature"]

    class _Reentrant(_Transport):
        """Mientras sirve la clave llega otro aviso: debe rendirse, no bloquearse."""

        def get(self, url: str, timeout: float, headers=None) -> Response:
            with pytest.raises(KeyUnavailable, match="en curso"):
                notices.handle(b"{}", header)
            raise NetworkError("corte")

    notices = DeletionNotices(db, _Auth(), _Reentrant(), _Clock(_FIXED), _TIMEOUT)
    with pytest.raises(KeyUnavailable):
        notices.handle(b"{}", header)


def test_tras_rechazar_un_kid_no_pregunta_por_otros_durante_60s(tmp_path: Path) -> None:
    database = _database(tmp_path)
    clock = _Clock(_FIXED)
    case = _fixture_case("VALID")
    transport = _Transport(Response(404, "{}", url="https://x"))
    notices = _notices(database, transport, clock=clock)

    with pytest.raises(InvalidNotice):
        notices.handle(_body(case), case["signature"])
    assert len(transport.calls) == 1

    body, header, key_response = _signed(_notice(), kid="kid-nuevo")
    transport.response = key_response
    clock.now = _FIXED + timedelta(seconds=59)
    with pytest.raises(KeyUnavailable):
        notices.handle(body, header)
    assert len(transport.calls) == 1

    clock.now = _FIXED + timedelta(seconds=61)
    assert notices.handle(body, header) == 0
    assert len(transport.calls) == 2


def test_kid_en_memoria_sigue_valiendo_durante_el_bloqueo(tmp_path: Path) -> None:
    database = _database(tmp_path)
    _seed(database)
    clock = _Clock(_FIXED)
    case = _fixture_case("VALID")
    transport = _Transport(_key_response(case))
    notices = _notices(database, transport, clock=clock)

    notices.handle(_body(case), case["signature"])
    assert len(transport.calls) == 1

    transport.response = Response(404, "{}", url="https://x")
    other_body, other_header, _ = _signed(_notice(), kid="kid-rechazado")
    with pytest.raises(InvalidNotice):
        notices.handle(other_body, other_header)
    assert len(transport.calls) == 2

    assert notices.handle(_body(case), case["signature"]) == 0
    assert len(transport.calls) == 2


def test_el_diccionario_de_claves_tiene_tope_de_32(tmp_path: Path) -> None:
    database = _database(tmp_path)
    case = _fixture_case("VALID")
    transport = _Transport(_key_response(case))
    notices = _notices(database, transport)

    for number in range(33):
        notices._public_key(f"kid-{number}")

    assert len(notices._keys) == 32
    assert "kid-0" not in notices._keys
    assert "kid-32" in notices._keys
    notices._public_key("kid-0")
    assert len(transport.calls) == 34
    assert len(notices._keys) == 32


def test_kid_conocido_y_caducado_se_renueva_durante_el_bloqueo(tmp_path: Path) -> None:
    database = _database(tmp_path)
    clock = _Clock(_FIXED)
    case = _fixture_case("VALID")
    transport = _Transport(_key_response(case))
    notices = _notices(database, transport, clock=clock)
    notices.handle(_body(case), case["signature"])

    clock.now = _FIXED + timedelta(minutes=61)
    transport.response = Response(404, "{}", url="https://x")
    other_body, other_header, _ = _signed(_notice(), kid="kid-falso")
    with pytest.raises(InvalidNotice):
        notices.handle(other_body, other_header)

    transport.response = _key_response(case)
    assert notices.handle(_body(case), case["signature"]) == 0
    assert len(transport.calls) == 3
